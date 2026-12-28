import hashlib
import logging
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from app.config import (
    DB_PATH,
    DB_SIDECAR_SUFFIXES,
    DEFAULT_RETENTION_DAYS,
    MAX_CONTENT_LENGTH,
    MAX_HISTORY_SIZE,
    MAX_IMAGE_BYTES,
    MAX_RETENTION_DAYS,
    PREVIEW_LENGTH,
    check_new_db_sidecars,
    db_file_exists,
)

log = logging.getLogger(__name__)

# Expiration applies only to unpinned entries. Keep the bound small enough that
# a malformed setting cannot silently retain private history indefinitely.
# Bounds live in app.config (single source with load_privacy_settings);
# re-exported here so existing imports keep working.
# Keep deleted pages on SQLite's freelist for later writes. A live VACUUM can
# block popup reads and new clipboard writes even on a separate WAL connection.
# Columns after image_data traverse overflow pages; only text needs its trailing metadata.
HISTORY_METADATA_COLUMNS = """history.id,
    CASE WHEN history.content_type IN ('text', 'file_paths')
        THEN COALESCE(NULLIF(history.original_content_len, 0), LENGTH(history.content))
        ELSE LENGTH(history.content) END AS content_len,
    history.content_type, history.timestamp, history.pinned, history.preview,
    CASE WHEN history.content_type IN ('text', 'file_paths') THEN history.truncated ELSE 0 END AS truncated"""


class _CorruptDatabase(sqlite3.DatabaseError):
    pass


class Database:
    def __init__(self, db_path=None, retention_days=DEFAULT_RETENTION_DAYS):
        if type(retention_days) is not int or not 1 <= retention_days <= MAX_RETENTION_DAYS:
            raise ValueError(f"retention_days must be an integer from 1 to {MAX_RETENTION_DAYS}")
        self.db_path = db_path or DB_PATH
        self.retention_days = retention_days
        self.lock = threading.Lock()
        self._closed = False
        self._last_expire_time = 0
        self.conn = self._open_or_recreate(self.db_path)
        try:
            self._initialize()
        except BaseException:
            self.conn.close()
            raise

    def _initialize(self):
        self.conn.row_factory = sqlite3.Row
        # SQLite LIKE only folds ASCII; preserve literal Unicode search without
        # storing a second copy of private text or loading image payloads.
        self.conn.create_function("unicode_contains", 2, self._unicode_contains)
        self.conn.execute("PRAGMA journal_mode=WAL").fetchone()
        self.conn.execute("PRAGMA busy_timeout=3000")
        self._create_tables()
        self._migrate()
        with self.lock, self._write_transaction_unlocked():
            self._maybe_expire(force=True)
            self._cleanup_unlocked()
        self._checkpoint()

    @contextmanager
    def _write_transaction_unlocked(self):
        """Commit a write and its retention changes together while self.lock is held."""
        previous_expire_time = self._last_expire_time
        try:
            with self.conn:
                yield
        except BaseException:
            self._last_expire_time = previous_expire_time
            raise

    @staticmethod
    def _text_hash(content):
        # Preserve full-copy deduplication without allocating a second copy
        # of arbitrarily long text in UTF-8.
        digest = hashlib.sha256()
        chunk_size = 64 * 1024
        for start in range(0, len(content), chunk_size):
            digest.update(content[start:start + chunk_size].encode("utf-8"))
        return digest.hexdigest()

    @classmethod
    def _build_text_record(cls, content):
        stored_content = content[:MAX_CONTENT_LENGTH]
        original_content_len = len(content)
        return {
            "content": stored_content,
            "content_hash": cls._text_hash(content),
            "original_content_len": original_content_len,
            "truncated": int(original_content_len > len(stored_content)),
            "preview": stored_content.lstrip()[:PREVIEW_LENGTH].replace('\n', ' ').replace('\r', ' ').rstrip(),
        }

    @staticmethod
    def _is_duplicate_text(row, content_type, content_hash, stored_content):
        if not row or row["content_type"] != content_type:
            return False
        columns = row.keys()  # sqlite3.Row membership tests values.
        if "content_hash" in columns and row["content_hash"]:
            return row["content_hash"] == content_hash
        return row["content"] == stored_content

    @staticmethod
    def _quarantine_db_files(db_path):
        timestamp = time.strftime("%Y%m%d%H%M%S")
        moved = []
        try:
            paths = [f"{db_path}{ext}" for ext in ("", *DB_SIDECAR_SUFFIXES)]
            tag = f".corrupt-{timestamp}"
            suffix = 1
            while any(db_file_exists(path + tag) for path in paths):
                suffix += 1
                tag = f".corrupt-{timestamp}-{suffix}"
            for path in paths:
                if db_file_exists(path):
                    # Windows rename refuses a file created after our collision check.
                    os.rename(path, path + tag)
                    moved.append((path, path + tag))
        except OSError as exc:
            incomplete = False
            for original, quarantined in reversed(moved):
                try:
                    os.rename(quarantined, original)
                except OSError:
                    incomplete = True
                    log.exception("Could not restore a quarantined history file")
            if incomplete:
                raise sqlite3.DatabaseError(
                    "History quarantine rollback incomplete. Keep all files for recovery."
                ) from exc
            raise sqlite3.DatabaseError("Failed to quarantine corrupt history files") from exc
        log.warning("Quarantined %d history files with suffix %s", len(moved), tag)

    @classmethod
    def _open_or_recreate(cls, db_path):
        """Open the database, recreating it if corrupted."""
        db_dir = os.path.dirname(os.path.abspath(db_path))
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
        # SQLite treats a zero-byte main file as new and can discard journals
        # on open. Refuse before giving SQLite access to the recovery files.
        if db_path != ":memory:" and (not db_file_exists(db_path) or not os.path.getsize(db_path)):
            check_new_db_sidecars(db_path)

        conn = None
        try:
            conn = sqlite3.connect(db_path, check_same_thread=False)
            result = conn.execute("PRAGMA integrity_check").fetchone()[0]
            if result != "ok":
                raise _CorruptDatabase("Database integrity check failed")
            return conn
        except sqlite3.DatabaseError as exc:
            if conn is not None:
                conn.close()
            # A lock, permission error or unavailable disk must never rename valid history.
            error_code = getattr(exc, "sqlite_errorcode", 0)
            is_corrupt = isinstance(exc, _CorruptDatabase) or (error_code & 0xFF) in (
                sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB,
            )
            if not is_corrupt:
                raise
            log.warning("Database corrupted, recreating: %s", db_path)
            cls._quarantine_db_files(db_path)
            check_new_db_sidecars(db_path)
            fresh_conn = sqlite3.connect(db_path, check_same_thread=False)
            try:
                result = fresh_conn.execute("PRAGMA integrity_check").fetchone()[0]
                if result != "ok":
                    raise sqlite3.DatabaseError(f"fresh database integrity check failed: {result}")
                return fresh_conn
            except sqlite3.DatabaseError:
                fresh_conn.close()
                raise sqlite3.DatabaseError(f"Failed to recreate database after corruption: {exc}")

    def _create_tables(self):
        with self.lock:
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS clipboard_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    content TEXT NOT NULL DEFAULT '',
                    content_type TEXT DEFAULT 'text',
                    timestamp REAL NOT NULL,
                    pinned INTEGER DEFAULT 0,
                    preview TEXT,
                    image_data BLOB,
                    image_hash TEXT,
                    content_hash TEXT,
                    original_content_len INTEGER DEFAULT 0,
                    truncated INTEGER DEFAULT 0
                )
            """)
            self.conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_timestamp
                ON clipboard_history(timestamp DESC)
            """)
            self.conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_pinned
                ON clipboard_history(pinned DESC, timestamp DESC)
            """)
            self.conn.commit()

    def _migrate(self):
        with self.lock:
            cursor = self.conn.execute("PRAGMA table_info(clipboard_history)")
            columns = {row["name"] for row in cursor.fetchall()}
            added = False
            if "image_data" not in columns:
                self.conn.execute("ALTER TABLE clipboard_history ADD COLUMN image_data BLOB")
                added = True
            if "image_hash" not in columns:
                self.conn.execute("ALTER TABLE clipboard_history ADD COLUMN image_hash TEXT")
                added = True
            if "content_hash" not in columns:
                self.conn.execute("ALTER TABLE clipboard_history ADD COLUMN content_hash TEXT")
                added = True
            if "original_content_len" not in columns:
                self.conn.execute(
                    "ALTER TABLE clipboard_history ADD COLUMN original_content_len INTEGER DEFAULT 0"
                )
                added = True
            if "truncated" not in columns:
                self.conn.execute("ALTER TABLE clipboard_history ADD COLUMN truncated INTEGER DEFAULT 0")
                added = True
            backfilled = self._backfill_text_metadata_unlocked()
            if backfilled:
                added = True
            if added:
                self.conn.commit()

    def _backfill_text_metadata_unlocked(self):
        cursor = self.conn.execute(
            """SELECT id, content FROM clipboard_history
               WHERE content_type IN ('text', 'file_paths')
               AND (content_hash IS NULL OR original_content_len = 0)"""
        )
        rows = cursor.fetchall()
        for row in rows:
            content = row["content"] or ""
            # Legacy rows carry no truncation metadata; mark truncated=0 blindly.
            # The original untruncated text is unrecoverable.
            self.conn.execute(
                """UPDATE clipboard_history
                   SET content_hash = ?, original_content_len = ?, truncated = 0
                   WHERE id = ?""",
                (self._text_hash(content), len(content), row["id"])
            )
        return bool(rows)

    def _checkpoint(self):
        try:
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        except sqlite3.DatabaseError:
            log.debug("WAL checkpoint skipped", exc_info=True)

    def add_entry(self, content, content_type="text", image_data=None):
        if content_type not in ("text", "file_paths", "image"):
            raise ValueError("Unsupported clipboard content type")
        if self._closed:
            return False
        if content_type == "image":
            return self._add_image_entry(image_data)

        if not content or "\0" in content or content[:MAX_CONTENT_LENGTH].isspace():
            return False

        try:
            record = self._build_text_record(content)
        except UnicodeEncodeError:
            # Unpaired UTF-16 surrogates cannot round-trip through SQLite.
            return False

        with self.lock:
            if self._closed:
                return False
            cursor = self.conn.execute(
                """SELECT id, content, content_type, content_hash
                   FROM clipboard_history
                   ORDER BY timestamp DESC, id DESC LIMIT 1"""
            )
            row = cursor.fetchone()
            if self._is_duplicate_text(row, content_type, record["content_hash"], record["content"]):
                self._touch_entry_unlocked(row["id"], expire=True)
                return False

            with self._write_transaction_unlocked():
                self.conn.execute(
                    """INSERT INTO clipboard_history (
                           content, content_type, timestamp, preview,
                           content_hash, original_content_len, truncated
                       ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        record["content"],
                        content_type,
                        time.time(),
                        record["preview"],
                        record["content_hash"],
                        record["original_content_len"],
                        record["truncated"],
                    )
                )
                self._cleanup_unlocked()
                self._maybe_expire()

        return True

    def _add_image_entry(self, image_data):
        if not image_data:
            return False
        if len(image_data) > MAX_IMAGE_BYTES:
            log.debug(
                "Image entry too large to store (%d bytes > %d), skipping",
                len(image_data),
                MAX_IMAGE_BYTES,
            )
            return False

        img_hash = hashlib.sha256(image_data).hexdigest()

        with self.lock:
            if self._closed:
                return False
            # Dedup: check last entry
            cursor = self.conn.execute(
                "SELECT id, image_hash FROM clipboard_history ORDER BY timestamp DESC, id DESC LIMIT 1"
            )
            row = cursor.fetchone()
            if row and row["image_hash"] == img_hash:
                self._touch_entry_unlocked(row["id"], expire=True)
                return False

            size_kb = len(image_data) // 1024
            preview = f"Image ({size_kb} KB)"

            with self._write_transaction_unlocked():
                self.conn.execute(
                    "INSERT INTO clipboard_history (content, content_type, timestamp, preview, image_data, image_hash) VALUES (?, ?, ?, ?, ?, ?)",
                    ("", "image", time.time(), preview, image_data, img_hash)
                )
                self._cleanup_unlocked()
                self._maybe_expire()

        return True

    @staticmethod
    def _unicode_contains(content, folded_query):
        text = content or ""
        # Fast path: an exact (C-level) substring hit implies a folded hit,
        # because casefold is monotone over substrings. Measured ~4x faster
        # on matching rows with identical totals; misses cost one extra scan.
        # The slow path keeps full Unicode semantics (SS/ß, dotted İ,
        # Cyrillic case).
        if folded_query in text:
            return True
        return folded_query in text.casefold()

    @staticmethod
    def _history_search_filter(search_query):
        if not search_query:
            return "", ()
        if re.search(r"[\x00\ud800-\udfff]", search_query):
            return "WHERE 0", ()

        folded_query = search_query.casefold()
        return (
            (
                "WHERE unicode_contains(content, ?) "
                "OR (content_type = 'image' AND unicode_contains(preview, ?))"
            ),
            (folded_query, folded_query),
        )

    def get_history(self, limit=50, offset=0, search_query=None):
        with self.lock:
            if self._closed:
                return []
            where_clause, params = self._history_search_filter(search_query)
            cursor = self.conn.execute(
                f"""SELECT {HISTORY_METADATA_COLUMNS}
                   FROM clipboard_history AS history
                   {where_clause}
                   ORDER BY pinned DESC, timestamp DESC, id DESC
                   LIMIT ? OFFSET ?""",
                (*params, limit, offset)
            )
            return [dict(row) for row in cursor.fetchall()]

    def get_history_page(self, limit=50, offset=0, search_query=None):
        """Return (metadata rows, matching total) from one consistent SQLite snapshot."""
        with self.lock:
            if self._closed:
                return [], 0
            return self._query_history_page(self.conn, limit, offset, search_query)

    def search_history_page(self, limit=50, offset=0, search_query=None):
        """Search on an independent read-only WAL connection, away from the writer lock.

        Returns None (not an empty page) when the read itself fails, so the
        popup can show "unavailable" instead of a false "no matches".
        """
        if self.db_path == ":memory:":
            return self.get_history_page(limit=limit, offset=offset, search_query=search_query)
        if self._closed:
            return [], 0
        # Path.as_uri escapes spaces, percent signs and Unicode in Windows paths.
        uri = Path(self.db_path).resolve().as_uri() + "?mode=ro"
        # A concurrent close/checkpoint must not raise out of a best-effort
        # search; report failure instead. No writer lock is taken here
        # so slow scans never block history reads or clipboard writes.
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=3.0)
            try:
                conn.row_factory = sqlite3.Row
                conn.create_function("unicode_contains", 2, self._unicode_contains)
                return self._query_history_page(conn, limit, offset, search_query)
            finally:
                conn.close()
        except sqlite3.OperationalError:
            return None

    @classmethod
    def _query_history_page(cls, conn, limit, offset, search_query):
        where_clause, params = cls._history_search_filter(search_query)
        # The windowed CTE evaluates Unicode matching once, retaining IDs and
        # ordering fields only. The left join preserves total for an empty page.
        rows = conn.execute(
            f"""WITH matches AS (
                    SELECT id, pinned, timestamp, COUNT(*) OVER () AS total
                    FROM clipboard_history {where_clause}
                ), page AS (
                    SELECT id FROM matches
                    ORDER BY pinned DESC, timestamp DESC, id DESC
                    LIMIT ? OFFSET ?
                )
                SELECT {HISTORY_METADATA_COLUMNS}, COALESCE(totals.total, 0) AS total
                FROM (SELECT MAX(total) AS total FROM matches) AS totals
                LEFT JOIN page ON 1
                LEFT JOIN clipboard_history AS history ON history.id = page.id
                ORDER BY history.pinned DESC, history.timestamp DESC, history.id DESC""",
            (*params, limit, offset),
        ).fetchall()
        total = rows[0]["total"]
        entries = []
        for row in rows:
            if row["id"] is not None:
                entry = dict(row)
                del entry["total"]
                entries.append(entry)
        return entries, total

    def get_history_count(self, search_query=None):
        with self.lock:
            if self._closed:
                return 0
            where_clause, params = self._history_search_filter(search_query)
            cursor = self.conn.execute(
                f"SELECT COUNT(*) as cnt FROM clipboard_history {where_clause}",
                params,
            )
            return cursor.fetchone()["cnt"]

    def get_entry(self, entry_id):
        with self.lock:
            if self._closed:
                return None
            cursor = self.conn.execute(
                "SELECT * FROM clipboard_history WHERE id = ?", (entry_id,)
            )
            row = cursor.fetchone()
            return dict(row) if row else None

    def get_image_data(self, entry_id):
        with self.lock:
            if self._closed:
                return None
            cursor = self.conn.execute(
                "SELECT image_data FROM clipboard_history WHERE id = ?", (entry_id,)
            )
            row = cursor.fetchone()
            return row["image_data"] if row else None

    def delete_entry(self, entry_id):
        with self.lock:
            if self._closed:
                return
            with self._write_transaction_unlocked():
                self.conn.execute(
                    "DELETE FROM clipboard_history WHERE id = ?", (entry_id,)
                )

    def touch_entry(self, entry_id):
        with self.lock:
            if self._closed:
                return
            self._touch_entry_unlocked(entry_id, expire=False)

    def _touch_entry_unlocked(self, entry_id, *, expire):
        with self._write_transaction_unlocked():
            self.conn.execute(
                "UPDATE clipboard_history SET timestamp = ? WHERE id = ?",
                (time.time(), entry_id),
            )
            if expire:
                # Renew a repeated copy before expiry can remove it after a long idle period.
                self._maybe_expire()

    def toggle_pin(self, entry_id):
        with self.lock:
            if self._closed:
                return
            with self._write_transaction_unlocked():
                self.conn.execute(
                    "UPDATE clipboard_history SET pinned = CASE WHEN pinned = 1 THEN 0 ELSE 1 END WHERE id = ?",
                    (entry_id,)
                )
                self._cleanup_unlocked()

    def clear_unpinned(self):
        with self.lock:
            if self._closed:
                return 0
            with self._write_transaction_unlocked():
                cursor = self.conn.execute("DELETE FROM clipboard_history WHERE pinned = 0")
            self._checkpoint()
            return cursor.rowcount

    def clear_all(self):
        with self.lock:
            if self._closed:
                return 0
            with self._write_transaction_unlocked():
                cursor = self.conn.execute("DELETE FROM clipboard_history")
            self._checkpoint()
            return cursor.rowcount

    def _cleanup_unlocked(self):
        """Apply the unpinned cap inside the caller's write transaction."""
        unpinned = self.conn.execute(
            "SELECT COUNT(*) as cnt FROM clipboard_history WHERE pinned = 0"
        ).fetchone()["cnt"]

        if unpinned > MAX_HISTORY_SIZE:
            to_delete = unpinned - MAX_HISTORY_SIZE
            self.conn.execute("""
                DELETE FROM clipboard_history WHERE id IN (
                    SELECT id FROM clipboard_history
                    WHERE pinned = 0
                    ORDER BY timestamp ASC, id ASC
                    LIMIT ?
                )
            """, (to_delete,))

    def _maybe_expire(self, *, force=False):
        """Run expiration at most once per hour (called inside lock)."""
        now = time.time()
        if not force and now - self._last_expire_time < 3600:
            return
        self._last_expire_time = now
        cutoff = now - self.retention_days * 86400
        self.conn.execute(
            "DELETE FROM clipboard_history WHERE pinned = 0 AND timestamp < ?",
            (cutoff,)
        )

    def close(self):
        with self.lock:
            self._closed = True
            if self.conn:
                self._checkpoint()
                self.conn.close()
                self.conn = None
