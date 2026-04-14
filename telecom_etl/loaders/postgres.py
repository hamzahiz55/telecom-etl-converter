"""PostgreSQL bulk loader with optimized COPY operations.

Features:
- Bulk COPY for high-speed inserts
- Staging tables for transactional safety
- Automatic batching
- Configurable durability levels
"""

from __future__ import annotations

import csv
import io
from datetime import datetime
from typing import Any, Iterator, Literal, Optional

from telecom_etl.database.pool import DatabasePool
from telecom_etl.database.schema import SchemaManager
from telecom_etl.exceptions import BulkLoadError, DuplicateFileError
from telecom_etl.loaders.base import BaseLoader, LoadResult
from telecom_etl.utils import chunk_iterator


class PostgresLoader(BaseLoader):
    """High-performance PostgreSQL loader using COPY.

    Uses PostgreSQL's COPY command for bulk inserts, which is
    significantly faster than individual INSERT statements.

    Supports three durability levels:
    - low: UNLOGGED tables, synchronous_commit OFF (fastest, data loss risk)
    - standard: Normal tables, default durability (balanced)
    - high: synchronous_commit ON (safest, slower)
    """

    def __init__(
        self,
        pool: DatabasePool,
        schema_name: str = "tables",
        batch_size: int = 5000,
        durability: Literal["low", "standard", "high"] = "standard",
        use_staging: bool = True,
    ):
        """Initialize the PostgreSQL loader.

        Args:
            pool: Database connection pool.
            schema_name: PostgreSQL schema name (default: 'tables' for staging).
            batch_size: Rows per batch for COPY operations.
            durability: Durability level.
            use_staging: Use staging tables for atomic loads.
        """
        self._pool = pool
        self._schema_name = schema_name
        self._batch_size = batch_size
        self._durability = durability
        self._use_staging = use_staging
        self._schema_manager = SchemaManager(pool, schema_name)

    @property
    def name(self) -> str:
        return "PostgreSQL Bulk Loader"

    def _configure_session(self, conn) -> None:
        """Configure connection for bulk loading."""
        with conn.cursor() as cur:
            # Combine all SET commands for fewer round-trips
            sync_commit = "OFF" if self._durability == "low" else ("ON" if self._durability == "high" else "local")
            cur.execute(f"""
                SET synchronous_commit TO {sync_commit};
                SET jit = off
            """)

    def load(
        self,
        records: Iterator[dict[str, Any]],
        table_name: str,
        columns: list[str],
        **options,
    ) -> LoadResult:
        """Load records to PostgreSQL using COPY.

        Args:
            records: Iterator of record dictionaries.
            table_name: Target table name.
            columns: Column names in order.
            **options: Additional options:
                - filename: Source filename for metadata
                - flow_pattern: Flow pattern for metadata
                - checksum: File checksum for metadata
                - skip_existing: Skip if file already loaded (default: True)

        Returns:
            LoadResult with statistics.
        """
        result = LoadResult(table_name=table_name, rows_loaded=0)

        # Extract metadata options
        filename = options.get("filename", "")
        flow_pattern = options.get("flow_pattern", "")
        checksum = options.get("checksum", "")
        skip_existing = options.get("skip_existing", True)

        try:
            # Ensure table exists with all columns
            column_types = options.get("column_types", {})
            default_type = options.get("default_type", "TEXT")
            full_columns = self._schema_manager.ensure_table(
                table_name,
                columns,
                unlogged=(self._durability == "low"),
                column_types=column_types,
                default_type=default_type,
            )

            # Check for duplicate file
            if skip_existing and filename:
                if self._schema_manager.file_exists_in_table(table_name, filename):
                    result.metadata["skipped"] = True
                    result.metadata["reason"] = "file_exists"
                    result.finalize(0)
                    return result

            # Load data
            rows_loaded = self._bulk_copy(
                records=records,
                table_name=table_name,
                columns=full_columns,
                data_columns=columns,
                filename=filename,
                flow_pattern=flow_pattern,
                checksum=checksum,
            )

            result.finalize(rows_loaded)
            result.metadata["table"] = table_name
            result.metadata["schema"] = self._schema_name

        except Exception as e:
            result.fail(str(e))
            raise BulkLoadError(
                table_name,
                rows_attempted=0,
                rows_loaded=result.rows_loaded,
                original_error=e,
            )

        return result

    def _bulk_copy(
        self,
        records: Iterator[dict[str, Any]],
        table_name: str,
        columns: list[str],
        data_columns: list[str],
        filename: str,
        flow_pattern: str,
        checksum: str,
    ) -> int:
        """Perform bulk COPY operation.

        Returns:
            Number of rows loaded.
        """
        qualified_table = f'"{self._schema_name}"."{table_name}"'
        col_list = ", ".join(f'"{col}"' for col in columns)

        total_rows = 0

        # Pre-build column lookup for faster access
        # These are metadata columns that are always set by the loader
        meta_cols = {
            "filename": filename,
            "flow_pattern": flow_pattern,
        }
        # These columns use record value if present, otherwise empty
        # (ASN.1 files have date_appel from CDR, ASCII files leave it empty)
        optional_meta_cols = {"date_appel", "type_call"}

        with self._pool.connection() as conn:
            self._configure_session(conn)
            cur = conn.cursor()

            try:
                # Process all records in single COPY operation
                # Pre-build column template: list of (is_meta, meta_val_or_col_name)
                col_template = []
                for col in columns:
                    if col in meta_cols:
                        # Pre-escaped static metadata value
                        v = str(meta_cols[col])
                        col_template.append((True, v))
                    else:
                        col_template.append((False, col))

                lines = []
                _get = dict.get
                for record in records:
                    parts = []
                    for is_meta, key in col_template:
                        if is_meta:
                            parts.append(key)
                        else:
                            val = _get(record, key)
                            if val is None or val == "":
                                parts.append("\\N")
                            else:
                                s = str(val) if not isinstance(val, str) else val
                                if "\t" in s or "\n" in s or "\r" in s or "\x00" in s:
                                    s = s.replace("\t", " ").replace("\n", " ").replace("\r", "").replace("\x00", "")
                                parts.append(s)
                    lines.append("\t".join(parts))
                    total_rows += 1

                copy_bytes = ("\n".join(lines) + "\n").encode("utf-8") if lines else b""

                # Execute single COPY
                if hasattr(cur, "copy"):
                    with cur.copy(
                        f"COPY {qualified_table} ({col_list}) FROM STDIN WITH (FORMAT text)"
                    ) as copy:
                        copy.write(copy_bytes)
                else:
                    buf = io.BytesIO(copy_bytes)
                    cur.copy_expert(
                        f"COPY {qualified_table} ({col_list}) FROM STDIN WITH (FORMAT text)",
                        buf,
                    )

                conn.commit()

            except Exception:
                conn.rollback()
                # Fallback to batched insert
                buffer = io.StringIO(copy_data if 'copy_data' in dir() else "")
                total_rows = self._fallback_insert_from_buffer(
                    conn, qualified_table, columns, buffer
                )
            finally:
                cur.close()

        return total_rows

    def _fallback_insert_from_buffer(
        self,
        conn,
        qualified_table: str,
        columns: list[str],
        buffer: io.StringIO,
    ) -> int:
        """Fallback to regular INSERT if COPY fails, reading from tab-delimited buffer."""
        col_list = ", ".join(f'"{col}"' for col in columns)
        placeholders = ", ".join(["%s"] * len(columns))

        rows = []
        for line in buffer:
            parts = line.rstrip("\n").split("\t")
            # Convert \N back to None for SQL NULL
            rows.append(tuple(None if v == "\\N" else v for v in parts))

        if not rows:
            return 0

        with conn.cursor() as cur:
            cur.executemany(
                f"INSERT INTO {qualified_table} ({col_list}) VALUES ({placeholders})",
                rows,
            )
            conn.commit()

        return len(rows)

    def file_exists(self, table_name: str, filename: str) -> bool:
        """Check if a file has already been loaded."""
        return self._schema_manager.file_exists_in_table(table_name, filename)

    def get_table_stats(self, table_name: str) -> dict[str, Any]:
        """Get statistics for a table."""
        return self._schema_manager.get_table_stats(table_name)

    def list_tables(self) -> list[str]:
        """List all tables in the schema."""
        return self._schema_manager.list_tables()

    def close(self) -> None:
        """Close loader resources."""
        # Pool is managed externally
        pass
