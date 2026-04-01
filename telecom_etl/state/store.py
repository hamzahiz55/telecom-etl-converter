"""State store for tracking processed files.

Uses SQLite for persistent, reliable state tracking.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Optional, Set


class StateStore:
    """SQLite-backed state store for file processing tracking.

    Tracks which files have been downloaded and converted to prevent
    duplicate processing.

    Example:
        store = StateStore(Path("state.db"))
        if not store.is_converted("source1", "/path/to/file"):
            # Process file
            store.mark_converted("source1", "/path/to/file", "abc123")
    """

    def __init__(self, db_path: Path):
        """Initialize state store.

        Args:
            db_path: Path to SQLite database file.
        """
        self._db_path = db_path
        self._lock = threading.Lock()
        self._init_db()

    def _init_db(self) -> None:
        """Initialize database schema."""
        self._db_path.parent.mkdir(parents=True, exist_ok=True)

        with self._connect() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS file_state (
                    source TEXT NOT NULL,
                    remote_path TEXT NOT NULL,
                    status TEXT NOT NULL,
                    checksum TEXT,
                    downloaded_at REAL,
                    converted_at REAL,
                    error_message TEXT,
                    PRIMARY KEY (source, remote_path)
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_status
                ON file_state(status)
            """)
            conn.commit()

    def _connect(self) -> sqlite3.Connection:
        """Get a database connection."""
        conn = sqlite3.connect(str(self._db_path), timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    def _key(self, source: str, remote_path: str) -> str:
        """Generate unique key for a file."""
        return f"{source}::{remote_path}"

    def is_converted(self, source: str, remote_path: str) -> bool:
        """Check if a file has been converted.

        Args:
            source: Source name.
            remote_path: Remote file path.

        Returns:
            True if file was successfully converted.
        """
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT status FROM file_state
                WHERE source = ? AND remote_path = ?
                """,
                (source, remote_path),
            ).fetchone()
            return row is not None and row["status"] == "converted"

    def is_downloaded(self, source: str, remote_path: str) -> bool:
        """Check if a file has been downloaded.

        Args:
            source: Source name.
            remote_path: Remote file path.

        Returns:
            True if file was downloaded.
        """
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT status FROM file_state
                WHERE source = ? AND remote_path = ?
                """,
                (source, remote_path),
            ).fetchone()
            return row is not None and row["status"] in ("downloaded", "converted")

    def mark_downloaded(
        self,
        source: str,
        remote_path: str,
        checksum: str = "",
    ) -> None:
        """Mark a file as downloaded.

        Args:
            source: Source name.
            remote_path: Remote file path.
            checksum: File checksum.
        """
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO file_state (source, remote_path, status, checksum, downloaded_at)
                VALUES (?, ?, 'downloaded', ?, ?)
                ON CONFLICT(source, remote_path) DO UPDATE SET
                    status = 'downloaded',
                    checksum = excluded.checksum,
                    downloaded_at = excluded.downloaded_at
                """,
                (source, remote_path, checksum, time.time()),
            )
            conn.commit()

    def mark_converted(
        self,
        source: str,
        remote_path: str,
        checksum: str = "",
    ) -> None:
        """Mark a file as converted.

        Args:
            source: Source name.
            remote_path: Remote file path.
            checksum: File checksum.
        """
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO file_state (source, remote_path, status, checksum, converted_at)
                VALUES (?, ?, 'converted', ?, ?)
                ON CONFLICT(source, remote_path) DO UPDATE SET
                    status = 'converted',
                    checksum = excluded.checksum,
                    converted_at = excluded.converted_at
                """,
                (source, remote_path, checksum, time.time()),
            )
            conn.commit()

    def mark_failed(
        self,
        source: str,
        remote_path: str,
        error_message: str,
    ) -> None:
        """Mark a file as failed.

        Args:
            source: Source name.
            remote_path: Remote file path.
            error_message: Error description.
        """
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO file_state (source, remote_path, status, error_message)
                VALUES (?, ?, 'failed', ?)
                ON CONFLICT(source, remote_path) DO UPDATE SET
                    status = 'failed',
                    error_message = excluded.error_message
                """,
                (source, remote_path, error_message),
            )
            conn.commit()

    def get_converted_keys(self) -> Set[str]:
        """Get all converted file keys.

        Returns:
            Set of "source::remote_path" keys.
        """
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT source, remote_path FROM file_state WHERE status = 'converted'"
            ).fetchall()
            return {self._key(row["source"], row["remote_path"]) for row in rows}

    def get_stats(self) -> dict[str, int]:
        """Get state statistics.

        Returns:
            Dictionary with counts by status.
        """
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) as count FROM file_state GROUP BY status"
            ).fetchall()
            return {row["status"]: row["count"] for row in rows}

    def clear(self, source: Optional[str] = None) -> int:
        """Clear state entries.

        Args:
            source: If provided, only clear entries for this source.

        Returns:
            Number of entries cleared.
        """
        with self._lock, self._connect() as conn:
            if source:
                result = conn.execute(
                    "DELETE FROM file_state WHERE source = ?",
                    (source,),
                )
            else:
                result = conn.execute("DELETE FROM file_state")
            conn.commit()
            return result.rowcount
