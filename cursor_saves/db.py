"""Safe SQLite reader/writer for Cursor's state.vscdb databases."""

import json
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

from . import paths


def _escape_like_prefix(prefix: str) -> str:
    """Escape SQLite LIKE wildcard characters (\\, %, _) for exact prefix matching."""
    return (
        prefix.replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )


class CursorDB:
    """Safe interface to a Cursor state.vscdb database.

    All reads are performed on a temporary copy of the database to avoid
    locking conflicts with a running Cursor instance. Writes operate on
    the original file and require Cursor to be closed.
    """

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._tmp_path: Optional[Path] = None
        self._conn: Optional[sqlite3.Connection] = None

    def _ensure_read_copy(self) -> sqlite3.Connection:
        """Copy the database to a private temp directory and open a read-only connection.

        Note: creates a temporary read-only copy in system temp
        (``tempfile.mkdtemp(prefix="cursaves-")``, mode ``0700``), which lives
        outside any ``--sandbox-root``. This connection is strictly read-only
        (``PRAGMA query_only = ON``), never writes to ``self.db_path``, and the
        temp directory is always removed on ``close()`` or on any setup error.
        """
        if self._conn is not None:
            return self._conn

        paths.assert_path_in_sandbox(self.db_path.parent, "read_database_dir")
        paths.assert_path_in_sandbox(self.db_path, "read_database")
        for suffix in ("-wal", "-shm"):
            sidecar = self.db_path.parent / (self.db_path.name + suffix)
            if sidecar.exists() or sidecar.is_symlink():
                paths.assert_path_in_sandbox(sidecar, f"read_database{suffix}")

        if not self.db_path.exists():
            raise FileNotFoundError(f"Database not found: {self.db_path}")

        # Copy the main db file and any WAL/SHM files into a private temp dir
        tmp_dir = tempfile.mkdtemp(prefix="cursaves-")
        tmp_db = Path(tmp_dir) / "state.vscdb"
        conn: Optional[sqlite3.Connection] = None
        try:
            shutil.copy2(self.db_path, tmp_db)

            # Also copy WAL and SHM if they exist (needed for recent writes)
            for suffix in ("-wal", "-shm"):
                wal_file = self.db_path.parent / (self.db_path.name + suffix)
                if wal_file.exists():
                    shutil.copy2(wal_file, Path(tmp_dir) / (tmp_db.name + suffix))

            conn = sqlite3.connect(str(tmp_db))
            # Checkpoint WAL into the temp copy only for consistent reads
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.OperationalError:
                pass  # Not in WAL mode, that's fine
            # Enforce read-only mode on the temp connection
            conn.execute("PRAGMA query_only = ON")

            self._tmp_path = tmp_db
            self._conn = conn
            return self._conn
        except Exception:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise

    def close(self):
        """Close connections and clean up temp files."""
        if self._conn:
            self._conn.close()
            self._conn = None
        if hasattr(self, "_write_conn") and self._write_conn:
            self._write_conn.close()
            self._write_conn = None
        if self._tmp_path:
            shutil.rmtree(self._tmp_path.parent, ignore_errors=True)
            self._tmp_path = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    # ── Read operations (on temp copy) ──────────────────────────────

    def get_item(self, key: str, table: str = "ItemTable") -> Optional[str]:
        """Get a value from the key-value store."""
        conn = self._ensure_read_copy()
        try:
            row = conn.execute(
                f"SELECT value FROM {table} WHERE key = ?", (key,)
            ).fetchone()
            if row is None:
                return None
            val = row[0]
            if isinstance(val, bytes):
                return val.decode("utf-8", errors="replace")
            return val
        except sqlite3.OperationalError:
            return None

    def get_item_binary(self, key: str, table: str = "ItemTable") -> Optional[bytes]:
        """Get a raw binary value from the key-value store."""
        conn = self._ensure_read_copy()
        try:
            row = conn.execute(
                f"SELECT value FROM {table} WHERE key = ?", (key,)
            ).fetchone()
            if row is None:
                return None
            val = row[0]
            if isinstance(val, str):
                return val.encode("utf-8")
            return val
        except sqlite3.OperationalError:
            return None

    def get_disk_kv(self, key: str) -> Optional[str]:
        """Get a value from the cursorDiskKV table."""
        return self.get_item(key, table="cursorDiskKV")

    def list_keys(self, prefix: str = "", table: str = "cursorDiskKV") -> list[str]:
        """List all keys in a table, optionally filtered by exact prefix."""
        conn = self._ensure_read_copy()
        try:
            if prefix:
                escaped = _escape_like_prefix(prefix)
                rows = conn.execute(
                    f"SELECT key FROM {table} WHERE key LIKE ? ESCAPE '\\'",
                    (escaped + "%",),
                ).fetchall()
            else:
                rows = conn.execute(f"SELECT key FROM {table}").fetchall()
            return [r[0] for r in rows]
        except sqlite3.OperationalError:
            return []

    def count_keys_by_chat_prefix(
        self, key_type: str, table: str = "cursorDiskKV"
    ) -> dict[str, int]:
        """Count keys grouped by chat ID for a given key type prefix.

        For example, key_type="bubbleId" counts all keys like
        "bubbleId:<uuid>:..." and returns {<uuid>: count, ...}.

        Uses a single SQL query — efficient even on large databases.
        """
        conn = self._ensure_read_copy()
        result: dict[str, int] = {}
        try:
            prefix = key_type + ":"
            rows = conn.execute(
                f"""SELECT SUBSTR(key, {len(prefix) + 1}, 36) AS cid, COUNT(*)
                    FROM {table}
                    WHERE key LIKE ?
                    GROUP BY cid""",
                (prefix + "%",),
            ).fetchall()
            for cid, count in rows:
                if cid and len(cid) == 36:
                    result[cid] = count
        except sqlite3.OperationalError:
            pass
        return result

    def get_json(self, key: str, table: str = "cursorDiskKV") -> Optional[Any]:
        """Get and parse a JSON value."""
        raw = self.get_item(key, table=table)
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return None

    # ── Write operations (on original file) ─────────────────────────

    def _get_write_conn(self) -> sqlite3.Connection:
        """Get or create a connection for write operations on the ORIGINAL database."""
        paths.assert_path_in_sandbox(self.db_path.parent, "database_dir")
        paths.assert_path_in_sandbox(self.db_path, "database")
        for suffix in ("-wal", "-shm"):
            paths.assert_path_in_sandbox(
                self.db_path.parent / (self.db_path.name + suffix),
                f"database{suffix}",
            )
        if not hasattr(self, "_write_conn") or self._write_conn is None:
            self._write_conn = sqlite3.connect(str(self.db_path))
        return self._write_conn

    def write_item(self, key: str, value: str, table: str = "ItemTable"):
        """Write a value to the key-value store on the ORIGINAL database.

        This operates directly on the original file, not the temp copy.
        Caller must ensure Cursor is not running.
        """
        conn = self._get_write_conn()
        conn.execute(
            f"INSERT OR REPLACE INTO {table} (key, value) VALUES (?, ?)",
            (key, value),
        )
        conn.commit()

    def write_disk_kv(self, key: str, value: str):
        """Write a value to cursorDiskKV on the ORIGINAL database."""
        self.write_item(key, value, table="cursorDiskKV")

    def write_json(self, key: str, data: Any, table: str = "cursorDiskKV"):
        """Write a JSON value to the ORIGINAL database."""
        self.write_item(key, json.dumps(data, separators=(",", ":")), table=table)

    def write_batch(self, items: list[tuple[str, Any]], table: str = "cursorDiskKV"):
        """Write multiple key-value pairs in a single transaction.

        Values may be ``str`` or ``bytes`` (e.g., JSON strings and binary agent blobs).
        Much faster and safer than calling write_item() in a loop -- uses one
        connection and one atomic transaction for all items.
        """
        if not items:
            return
        conn = self._get_write_conn()
        if not conn.in_transaction:
            conn.execute("BEGIN")
        try:
            conn.executemany(
                f"INSERT OR REPLACE INTO {table} (key, value) VALUES (?, ?)",
                items,
            )
            conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise

    def write_json_batch(self, items: list[tuple[str, Any]], table: str = "cursorDiskKV"):
        """Write multiple JSON key-value pairs in a single transaction."""
        serialized = [
            (key, json.dumps(data, separators=(",", ":")))
            for key, data in items
        ]
        self.write_batch(serialized, table=table)

    def write_and_delete_batch(
        self,
        write_items: list[tuple[str, Any]],
        delete_keys: list[str],
        table: str = "cursorDiskKV",
    ) -> int:
        """Atomically upsert ``write_items`` and delete exact ``delete_keys`` in one transaction.

        If any statement fails, rolls back the entire transaction so no partial
        writes or deletions survive. Enforces sandbox containment via ``_get_write_conn()``.
        Returns the number of deleted rows.
        """
        if not write_items and not delete_keys:
            return 0
        conn = self._get_write_conn()
        if not conn.in_transaction:
            conn.execute("BEGIN")
        try:
            if write_items:
                conn.executemany(
                    f"INSERT OR REPLACE INTO {table} (key, value) VALUES (?, ?)",
                    write_items,
                )
            deleted = 0
            for batch_start in range(0, len(delete_keys), 500):
                batch = delete_keys[batch_start:batch_start + 500]
                placeholders = ",".join("?" for _ in batch)
                cur = conn.execute(
                    f"DELETE FROM {table} WHERE key IN ({placeholders})",
                    batch,
                )
                deleted += cur.rowcount
            conn.commit()
            return deleted
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise

    def delete_keys(self, keys: list[str], table: str = "cursorDiskKV") -> int:
        """Delete multiple keys in a single transaction on the ORIGINAL database.

        Returns the number of rows deleted.
        """
        if not keys:
            return 0
        conn = self._get_write_conn()
        conn.execute("BEGIN")
        try:
            total = 0
            for batch_start in range(0, len(keys), 500):
                batch = keys[batch_start:batch_start + 500]
                placeholders = ",".join("?" for _ in batch)
                cur = conn.execute(
                    f"DELETE FROM {table} WHERE key IN ({placeholders})", batch
                )
                total += cur.rowcount
            conn.execute("COMMIT")
            return total
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def delete_keys_by_prefix(self, prefix: str, table: str = "cursorDiskKV") -> int:
        """Delete all keys matching an exact prefix on the ORIGINAL database.

        Escapes SQLite LIKE wildcards (%, _, \\) so prefixes containing
        underscores (e.g. subagent IDs) never match unrelated keys.
        Returns the number of rows deleted.
        """
        conn = self._get_write_conn()
        escaped = _escape_like_prefix(prefix)
        cur = conn.execute(
            f"DELETE FROM {table} WHERE key LIKE ? ESCAPE '\\'",
            (escaped + "%",),
        )
        conn.commit()
        return cur.rowcount

    def replace_composer_records(
        self,
        composer_id: str,
        items: list[tuple[str, Any]],
        table: str = "cursorDiskKV",
    ) -> int:
        """Atomically replace all per-conversation records for ``composer_id``.

        Inside a single SQLite transaction:
          1. Deletes ``composerData:{composer_id}``
          2. Deletes exact prefixes ``bubbleId:{composer_id}:``,
             ``checkpointId:{composer_id}:``, and
             ``messageRequestContext:{composer_id}:``
          3. Inserts/replaces all ``items`` (including shared ``composer.content.*``
             and ``agentKv:blob:*`` records without deleting any existing shared blobs)

        If any statement fails, the entire transaction is rolled back so prior
        local records remain intact. Returns total rows deleted prior to insert.
        """
        conn = self._get_write_conn()
        if not conn.in_transaction:
            conn.execute("BEGIN")
        try:
            deleted = 0
            cur = conn.execute(
                f"DELETE FROM {table} WHERE key = ?",
                (f"composerData:{composer_id}",),
            )
            deleted += cur.rowcount

            for prefix in (
                f"bubbleId:{composer_id}:",
                f"checkpointId:{composer_id}:",
                f"messageRequestContext:{composer_id}:",
            ):
                escaped = _escape_like_prefix(prefix)
                cur = conn.execute(
                    f"DELETE FROM {table} WHERE key LIKE ? ESCAPE '\\'",
                    (escaped + "%",),
                )
                deleted += cur.rowcount

            if items:
                conn.executemany(
                    f"INSERT OR REPLACE INTO {table} (key, value) VALUES (?, ?)",
                    items,
                )
            conn.commit()
            return deleted
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise



def backup_db(db_path: Path, keep: int = 2) -> Path:
    """Create a consistent, standalone, verified SQLite backup of a database file.

    Uses SQLite's online backup API (``Connection.backup()``) with a read-only
    source connection (``mode=ro``) so WAL-mode databases produce a self-contained
    single-file backup without copying ``-wal`` or ``-shm`` sidecars.

    Verifies the completed backup with ``PRAGMA quick_check`` (requiring exactly
    ``ok``). If backup or verification fails, closes connections, removes the
    incomplete destination file, preserves the original database, and skips
    retention pruning.

    Keeps only the most recent ``keep`` backups (default 2; must be ``>= 1`` so
    the newly created backup is always retained) and prunes older ones only
    after the new backup has been verified.
    """
    from datetime import datetime

    if isinstance(keep, bool) or not isinstance(keep, int) or keep < 1:
        raise ValueError(f"keep must be an integer >= 1, got {keep!r}")

    db_path = Path(db_path)
    paths.assert_path_in_sandbox(db_path.parent, "backup_dir")
    paths.assert_path_in_sandbox(db_path, "backup_source_db")
    for suffix in ("-wal", "-shm"):
        sidecar = db_path.parent / (db_path.name + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            paths.assert_path_in_sandbox(sidecar, f"backup_source{suffix}")

    if not db_path.exists():
        raise FileNotFoundError(f"Database not found for backup: {db_path}")

    # Generate a collision-resistant filename with microsecond precision + exclusive creation
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    backup_path: Optional[Path] = None
    for attempt in range(100):
        suffix_num = "" if attempt == 0 else f"_{attempt}"
        candidate = (
            db_path.parent
            / f"{db_path.stem}.backup_{timestamp}{suffix_num}{db_path.suffix}"
        )
        paths.assert_path_in_sandbox(candidate, "backup_db")
        try:
            fd = os.open(str(candidate), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
            backup_path = candidate
            break
        except FileExistsError:
            continue

    if backup_path is None:
        raise RuntimeError(f"Could not allocate unique backup filename for {db_path}")

    src_conn: Optional[sqlite3.Connection] = None
    dst_conn: Optional[sqlite3.Connection] = None
    verify_conn: Optional[sqlite3.Connection] = None
    try:
        src_uri = f"file:{quote(str(db_path.resolve()))}?mode=ro"
        src_conn = sqlite3.connect(src_uri, uri=True, timeout=5.0)
        dst_conn = sqlite3.connect(str(backup_path))
        src_conn.backup(dst_conn)
        # Switch the standalone backup out of WAL mode so it has no -wal/-shm sidecars
        dst_conn.execute("PRAGMA journal_mode=DELETE")
        dst_conn.close()
        dst_conn = None
        src_conn.close()
        src_conn = None

        verify_uri = f"file:{quote(str(backup_path.resolve()))}?mode=ro"
        verify_conn = sqlite3.connect(verify_uri, uri=True)
        check_rows = verify_conn.execute("PRAGMA quick_check").fetchall()
        verify_conn.close()
        verify_conn = None

        if check_rows != [("ok",)]:
            raise RuntimeError(
                f"Backup verification failed for {backup_path.name}: {check_rows}"
            )
    except Exception:
        for conn in (verify_conn, dst_conn, src_conn):
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        if backup_path.exists() or backup_path.is_symlink():
            paths.assert_path_in_sandbox(backup_path, "incomplete_backup")
            if backup_path.is_symlink():
                raise paths.SandboxViolationError(
                    f"Refusing to unlink symlink during backup cleanup: {backup_path}"
                )
            backup_path.unlink(missing_ok=True)
        for suffix in ("-wal", "-shm"):
            stray = backup_path.parent / (backup_path.name + suffix)
            if stray.exists() or stray.is_symlink():
                paths.assert_path_in_sandbox(stray, f"incomplete_backup{suffix}")
                if stray.is_symlink():
                    raise paths.SandboxViolationError(
                        f"Refusing to unlink symlink sidecar during backup cleanup: {stray}"
                    )
                stray.unlink(missing_ok=True)
        raise

    # Prune old backups ONLY after the new backup has been verified
    pattern = f"{db_path.stem}.backup_*{db_path.suffix}"
    old_backups = sorted(
        db_path.parent.glob(pattern),
        key=lambda p: p.lstat().st_mtime,
        reverse=True,
    )
    for stale in old_backups[keep:]:
        paths.assert_path_in_sandbox(stale, "stale_backup")
        stale.unlink(missing_ok=True)
        for suffix in ("-wal", "-shm"):
            sidecar = stale.parent / (stale.name + suffix)
            if sidecar.exists() or sidecar.is_symlink():
                paths.assert_path_in_sandbox(sidecar, f"stale_backup{suffix}")
                sidecar.unlink(missing_ok=True)

    return backup_path
