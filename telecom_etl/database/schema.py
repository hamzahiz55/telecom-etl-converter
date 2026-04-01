"""Database schema management for dynamic table creation.

Handles:
- Table creation based on parsed schemas
- Column additions for schema evolution
- Metadata column management
"""

from __future__ import annotations

import threading
from typing import Any, Optional

from telecom_etl.database.pool import DatabasePool
from telecom_etl.exceptions import SchemaError
from telecom_etl.utils import sanitize_identifier


# Standard metadata columns added to all tables
METADATA_COLUMNS = ("filename", "flow_pattern", "date_appel", "type_call")


class SchemaManager:
    """Manages database table schemas.

    Handles dynamic table creation and schema evolution as new
    columns are discovered in incoming files.
    """

    def __init__(self, pool: DatabasePool, schema_name: str = "tables"):
        """Initialize schema manager.

        Args:
            pool: Database connection pool.
            schema_name: PostgreSQL schema name (default: 'tables' for staging).
        """
        self._pool = pool
        self._schema = schema_name
        self._table_columns: dict[str, list[str]] = {}
        self._lock = threading.Lock()
        self._schema_ensured = False

    def ensure_schema(self) -> None:
        """Ensure the PostgreSQL schema exists."""
        if self._schema_ensured:
            return

        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(f'CREATE SCHEMA IF NOT EXISTS "{self._schema}"')
                conn.commit()
        self._schema_ensured = True

    def _qualified_name(self, table: str) -> str:
        """Get fully qualified table name."""
        return f'"{self._schema}"."{table}"'

    def get_table_columns(self, table: str) -> list[str]:
        """Get existing columns for a table.

        Args:
            table: Table name.

        Returns:
            List of column names, empty if table doesn't exist.
        """
        # Check cache first
        if table in self._table_columns:
            return self._table_columns[table].copy()

        with self._pool.cursor() as cur:
            cur.execute(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = %s AND table_name = %s
                ORDER BY ordinal_position
                """,
                (self._schema, table),
            )
            columns = [row[0] for row in cur.fetchall()]

        if columns:
            self._table_columns[table] = columns
        return columns

    def table_exists(self, table: str) -> bool:
        """Check if a table exists.

        Args:
            table: Table name.

        Returns:
            True if table exists.
        """
        return len(self.get_table_columns(table)) > 0

    def ensure_table(
        self,
        table: str,
        columns: list[str],
        unlogged: bool = False,
        column_types: dict[str, str] | None = None,
        default_type: str = "TEXT",
    ) -> list[str]:
        """Ensure a table exists with the required columns.

        Creates the table if it doesn't exist, or adds missing columns
        if it does exist.

        Args:
            table: Table name (will be sanitized).
            columns: Required column names.
            unlogged: Create as UNLOGGED table (faster, less durable).
            column_types: Optional dict mapping column names to SQL types
                (e.g. {"imsi": "VARCHAR(20)", "duration": "VARCHAR(10)"}).
            default_type: Default SQL type for columns not in column_types.

        Returns:
            Full list of table columns (including metadata).
        """
        self.ensure_schema()
        table = sanitize_identifier(table)
        if column_types is None:
            column_types = {}

        def _col_type(col: str) -> str:
            return column_types.get(col, default_type)

        with self._lock:
            existing = self.get_table_columns(table)

            if not existing:
                # Create new table
                all_columns = list(columns)
                for meta in METADATA_COLUMNS:
                    if meta not in all_columns:
                        all_columns.append(meta)

                col_defs = ", ".join(
                    f'"{col}" {_col_type(col)}' for col in all_columns
                )
                table_type = "UNLOGGED TABLE" if unlogged else "TABLE"

                try:
                    with self._pool.connection() as conn:
                        with conn.cursor() as cur:
                            cur.execute(
                                f"CREATE {table_type} IF NOT EXISTS "
                                f"{self._qualified_name(table)} ({col_defs})"
                            )
                            conn.commit()
                except Exception as e:
                    raise SchemaError(
                        f"Failed to create table: {e}",
                        table=table,
                        operation="CREATE",
                        original_error=e,
                    )

                self._table_columns[table] = all_columns
                return all_columns

            # Table exists - add missing columns
            missing_data_cols = [c for c in columns if c not in existing]
            missing_meta_cols = [c for c in METADATA_COLUMNS if c not in existing]
            missing = missing_data_cols + missing_meta_cols

            if missing:
                try:
                    with self._pool.connection() as conn:
                        with conn.cursor() as cur:
                            for col in missing:
                                cur.execute(
                                    f'ALTER TABLE {self._qualified_name(table)} '
                                    f'ADD COLUMN "{col}" {_col_type(col)}'
                                )
                            conn.commit()
                except Exception as e:
                    raise SchemaError(
                        f"Failed to add columns: {e}",
                        table=table,
                        operation="ALTER",
                        original_error=e,
                    )

                existing.extend(missing)
                self._table_columns[table] = existing

            return existing

    def file_exists_in_table(self, table: str, filename: str) -> bool:
        """Check if a file has already been loaded into a table.

        Args:
            table: Table name.
            filename: Filename to check.

        Returns:
            True if file already exists in table.
        """
        table = sanitize_identifier(table)
        if not self.table_exists(table):
            return False

        with self._pool.cursor() as cur:
            cur.execute(
                f'SELECT 1 FROM {self._qualified_name(table)} '
                'WHERE "filename" = %s LIMIT 1',
                (filename,),
            )
            return cur.fetchone() is not None

    def get_row_count(self, table: str) -> int:
        """Get approximate row count for a table.

        Args:
            table: Table name.

        Returns:
            Approximate row count.
        """
        table = sanitize_identifier(table)
        if not self.table_exists(table):
            return 0

        with self._pool.cursor() as cur:
            # Use statistics for large tables (faster)
            cur.execute(
                """
                SELECT reltuples::bigint
                FROM pg_class
                WHERE relname = %s
                """,
                (table,),
            )
            result = cur.fetchone()
            if result and result[0] > 0:
                return result[0]

            # Fall back to COUNT for small tables
            cur.execute(f'SELECT COUNT(*) FROM {self._qualified_name(table)}')
            return cur.fetchone()[0]

    def drop_table(self, table: str) -> None:
        """Drop a table.

        Args:
            table: Table name.
        """
        table = sanitize_identifier(table)
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(f'DROP TABLE IF EXISTS {self._qualified_name(table)}')
                conn.commit()

        if table in self._table_columns:
            del self._table_columns[table]

    def truncate_table(self, table: str) -> None:
        """Truncate a table (delete all rows).

        Args:
            table: Table name.
        """
        table = sanitize_identifier(table)
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(f'TRUNCATE {self._qualified_name(table)}')
                conn.commit()

    def list_tables(self) -> list[str]:
        """List all tables in the schema.

        Returns:
            List of table names.
        """
        with self._pool.cursor() as cur:
            cur.execute(
                """
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = %s
                ORDER BY table_name
                """,
                (self._schema,),
            )
            return [row[0] for row in cur.fetchall()]

    def get_table_stats(self, table: str) -> dict[str, Any]:
        """Get statistics for a table.

        Args:
            table: Table name.

        Returns:
            Dictionary with table statistics.
        """
        table = sanitize_identifier(table)
        stats = {
            "table": table,
            "schema": self._schema,
            "exists": self.table_exists(table),
        }

        if not stats["exists"]:
            return stats

        stats["columns"] = self.get_table_columns(table)
        stats["column_count"] = len(stats["columns"])
        stats["row_count"] = self.get_row_count(table)

        # Get size info
        with self._pool.cursor() as cur:
            cur.execute(
                """
                SELECT pg_size_pretty(pg_total_relation_size(%s))
                """,
                (f"{self._schema}.{table}",),
            )
            result = cur.fetchone()
            stats["size"] = result[0] if result else "unknown"

        return stats
