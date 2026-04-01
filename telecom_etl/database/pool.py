"""Database connection pooling for PostgreSQL.

Provides efficient connection management with:
- Connection pooling (reuse connections)
- Health checks
- Automatic reconnection
- Context manager support
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Any, Generator, Optional

from config.settings import DatabaseSettings, get_settings
from telecom_etl.exceptions import DatabaseConnectionError


class DatabasePool:
    """PostgreSQL connection pool manager.

    Uses psycopg3's built-in connection pool for efficient
    connection management.

    Example:
        pool = DatabasePool(settings.db)

        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM table")
                rows = cur.fetchall()

        pool.close()
    """

    def __init__(
        self,
        settings: DatabaseSettings,
        min_size: int | None = None,
        max_size: int | None = None,
    ):
        """Initialize the connection pool.

        Args:
            settings: Database connection settings.
            min_size: Minimum pool size (default: settings.pool_size).
            max_size: Maximum pool size (default: pool_size + overflow).
        """
        self._settings = settings
        self._min_size = min_size or settings.pool_size
        self._max_size = max_size or (settings.pool_size + settings.pool_overflow)
        self._pool = None
        self._lock = threading.Lock()
        self._psycopg = None

    def _get_psycopg(self):
        """Lazy import psycopg."""
        if self._psycopg is None:
            try:
                import psycopg
                from psycopg_pool import ConnectionPool
                self._psycopg = psycopg
                self._pool_class = ConnectionPool
            except ImportError:
                # Fall back to psycopg2
                try:
                    import psycopg2
                    from psycopg2 import pool as pg_pool
                    self._psycopg = psycopg2
                    self._pool_class = pg_pool.ThreadedConnectionPool
                    self._use_psycopg2 = True
                except ImportError as e:
                    raise DatabaseConnectionError(
                        self._settings.host,
                        self._settings.port,
                        self._settings.name,
                        e,
                    ) from e
            else:
                self._use_psycopg2 = False
        return self._psycopg

    def _create_pool(self):
        """Create the underlying connection pool."""
        self._get_psycopg()

        conninfo = (
            f"host={self._settings.host} "
            f"port={self._settings.port} "
            f"dbname={self._settings.name} "
            f"user={self._settings.user} "
            f"password={self._settings.password} "
            f"sslmode={self._settings.ssl_mode} "
            f"connect_timeout={self._settings.connect_timeout}"
        )

        try:
            if self._use_psycopg2:
                self._pool = self._pool_class(
                    self._min_size,
                    self._max_size,
                    host=self._settings.host,
                    port=self._settings.port,
                    dbname=self._settings.name,
                    user=self._settings.user,
                    password=self._settings.password,
                    sslmode=self._settings.ssl_mode,
                    connect_timeout=self._settings.connect_timeout,
                )
            else:
                self._pool = self._pool_class(
                    conninfo=conninfo,
                    min_size=self._min_size,
                    max_size=self._max_size,
                    open=True,
                )
        except Exception as e:
            raise DatabaseConnectionError(
                self._settings.host,
                self._settings.port,
                self._settings.name,
                e,
            )

    def _ensure_pool(self) -> None:
        """Ensure pool is initialized."""
        if self._pool is None:
            with self._lock:
                if self._pool is None:
                    self._create_pool()

    @contextmanager
    def connection(self) -> Generator[Any, None, None]:
        """Get a connection from the pool.

        Yields:
            Database connection.

        Example:
            with pool.connection() as conn:
                # use connection
        """
        self._ensure_pool()

        if self._use_psycopg2:
            conn = self._pool.getconn()
            try:
                yield conn
            finally:
                self._pool.putconn(conn)
        else:
            with self._pool.connection() as conn:
                yield conn

    @contextmanager
    def cursor(self) -> Generator[Any, None, None]:
        """Get a cursor from a pooled connection.

        Convenience method that handles both connection and cursor.

        Yields:
            Database cursor.

        Example:
            with pool.cursor() as cur:
                cur.execute("SELECT 1")
        """
        with self.connection() as conn:
            with conn.cursor() as cur:
                yield cur

    def execute(self, query: str, params: tuple | None = None) -> Any:
        """Execute a query and return results.

        Args:
            query: SQL query string.
            params: Query parameters.

        Returns:
            Query results for SELECT, None for other statements.
        """
        with self.cursor() as cur:
            cur.execute(query, params)
            if cur.description:
                return cur.fetchall()
            return None

    def execute_many(self, query: str, params_list: list[tuple]) -> int:
        """Execute a query with multiple parameter sets.

        Args:
            query: SQL query string.
            params_list: List of parameter tuples.

        Returns:
            Number of rows affected.
        """
        with self.connection() as conn:
            with conn.cursor() as cur:
                if self._use_psycopg2:
                    cur.executemany(query, params_list)
                else:
                    cur.executemany(query, params_list)
                conn.commit()
                return cur.rowcount

    def health_check(self) -> bool:
        """Check if database connection is healthy.

        Returns:
            True if connection is working.
        """
        try:
            result = self.execute("SELECT 1")
            return result is not None and result[0][0] == 1
        except Exception:
            return False

    def close(self) -> None:
        """Close all connections in the pool."""
        if self._pool is not None:
            with self._lock:
                if self._pool is not None:
                    if self._use_psycopg2:
                        self._pool.closeall()
                    else:
                        self._pool.close()
                    self._pool = None

    @property
    def stats(self) -> dict[str, Any]:
        """Get pool statistics.

        Returns:
            Dictionary with pool stats.
        """
        if self._pool is None:
            return {"status": "not_initialized"}

        if self._use_psycopg2:
            return {
                "status": "active",
                "min_size": self._min_size,
                "max_size": self._max_size,
            }
        else:
            return {
                "status": "active",
                "min_size": self._pool.min_size,
                "max_size": self._pool.max_size,
                "size": self._pool.get_stats().get("pool_size", 0),
                "available": self._pool.get_stats().get("pool_available", 0),
            }

    def __enter__(self) -> "DatabasePool":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()


# Global pool instance
_global_pool: Optional[DatabasePool] = None
_pool_lock = threading.Lock()


def get_pool(settings: DatabaseSettings | None = None) -> DatabasePool:
    """Get or create the global database pool.

    Args:
        settings: Optional database settings (uses default if not provided).

    Returns:
        DatabasePool instance.
    """
    global _global_pool

    if _global_pool is None:
        with _pool_lock:
            if _global_pool is None:
                if settings is None:
                    settings = get_settings().db
                _global_pool = DatabasePool(settings)

    return _global_pool


def close_pool() -> None:
    """Close the global database pool."""
    global _global_pool
    if _global_pool is not None:
        _global_pool.close()
        _global_pool = None
