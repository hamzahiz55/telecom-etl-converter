"""CSV/Delimited file parser with schema support.

Handles various delimited formats:
- CSV (comma-separated)
- PSV (pipe-separated)
- SSV (semicolon-separated)

Features:
- Automatic delimiter detection
- Schema-based header mapping
- Streaming for large files
- Encoding fallback (UTF-8 -> Latin-1)
"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Any, Iterator, Optional

from telecom_etl.exceptions import (
    DecodingError,
    HeaderMismatchError,
    InvalidFormatError,
    ParserError,
    SchemaNotFoundError,
)
from telecom_etl.models import CSVSchema, FileMetadata
from telecom_etl.parsers.base import BaseParser, ParserResult, SchemaAwareParser
from telecom_etl.utils import (
    detect_delimiter,
    extract_flow_token,
    looks_like_header,
    normalize_headers,
    sanitize_identifier,
)


SAMPLE_LINES = 50
DELIMITERS = (",", ";", "|")


class CSVParser(SchemaAwareParser):
    """Parser for CSV and delimited text files."""

    def __init__(
        self,
        schemas: list[CSVSchema] | None = None,
        schema_catalog_path: Path | None = None,
        default_encoding: str = "utf-8",
        fallback_encoding: str = "latin-1",
        auto_register_schemas: bool = True,
    ):
        """Initialize CSV parser.

        Args:
            schemas: List of CSV schema definitions.
            schema_catalog_path: Path to JSON schema catalog file.
            default_encoding: Primary encoding to try.
            fallback_encoding: Fallback encoding if primary fails.
            auto_register_schemas: Auto-save new schemas to catalog.
        """
        super().__init__(schemas)
        self._default_encoding = default_encoding
        self._fallback_encoding = fallback_encoding
        self._schema_catalog_path = schema_catalog_path
        self._auto_register = auto_register_schemas

        if schema_catalog_path and schema_catalog_path.exists():
            self._load_schema_catalog(schema_catalog_path)

    @property
    def name(self) -> str:
        return "CSV Parser"

    @property
    def supported_extensions(self) -> tuple[str, ...]:
        return (".csv", ".txt", ".dat", ".add", ".psv", ".tsv", ".uml", ".log", ".asc", ".unl")

    def _load_schema_catalog(self, path: Path) -> None:
        """Load schemas from JSON catalog file."""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            for entry in data.get("schemas", []):
                schema = CSVSchema(
                    name=entry["name"],
                    patterns=entry.get("patterns", [entry.get("pattern", "")]),
                    headers=entry["headers"],
                    delimiter=entry.get("delimiter", ","),
                    table=entry.get("table"),
                    column_types=entry.get("column_types", {}),
                    default_type=entry.get("default_type", "VARCHAR(255)"),
                )
                self.register_schema(schema)
        except Exception as e:
            raise ParserError(f"Failed to load schema catalog: {e}")

    @staticmethod
    def _compute_varchar_type(max_len: int) -> str:
        """Convert a max length to an optimal VARCHAR(n) type."""
        import math
        optimal = max(10, math.ceil(max_len * 1.2))
        for threshold in (10, 20, 30, 50, 100, 150, 200, 255, 500, 1000):
            if optimal <= threshold:
                return f"VARCHAR({threshold})"
        return f"VARCHAR({((optimal // 500) + 1) * 500})"

    def _profile_column_lengths(
        self,
        file_path: Path,
        headers: list[str],
        delimiter: str,
        encoding: str,
        skip_header: bool = True,
    ) -> dict[str, str]:
        """Scan file to compute max value length per column.

        Returns a dict of column_name -> VARCHAR(n) type strings.
        """
        col_maxes: dict[str, int] = {}
        try:
            with open(file_path, encoding=encoding, errors="replace") as f:
                reader = csv.reader(f, delimiter=delimiter)
                if skip_header:
                    next(reader, None)
                for row in reader:
                    for i, val in enumerate(row):
                        if i < len(headers):
                            val_len = len(val)
                            if val_len > col_maxes.get(headers[i], 0):
                                col_maxes[headers[i]] = val_len
        except Exception:
            return {}

        return {col: self._compute_varchar_type(mx) for col, mx in col_maxes.items()}

    def _profile_column_lengths_from_content(
        self,
        content: str,
        headers: list[str],
        delimiter: str,
        skip_header: bool = True,
    ) -> dict[str, str]:
        """Profile column lengths from in-memory string content (no extra file read)."""
        col_maxes: dict[str, int] = {}
        try:
            reader = csv.reader(io.StringIO(content), delimiter=delimiter)
            if skip_header:
                next(reader, None)
            num_headers = len(headers)
            for row in reader:
                for i, val in enumerate(row):
                    if i < num_headers:
                        val_len = len(val)
                        if val_len > col_maxes.get(headers[i], 0):
                            col_maxes[headers[i]] = val_len
        except Exception:
            return {}

        return {col: self._compute_varchar_type(mx) for col, mx in col_maxes.items()}

    def _save_schema_to_catalog(
        self,
        schema_name: str,
        pattern: str,
        headers: list[str],
        delimiter: str,
        column_types: dict[str, str] | None = None,
    ) -> None:
        """Save a new schema to the catalog file.

        Args:
            schema_name: Name for the new schema.
            pattern: File pattern to match.
            headers: Column headers.
            delimiter: Field delimiter.
            column_types: Optional dict of column -> VARCHAR(n) types.
        """
        if not self._schema_catalog_path:
            return

        try:
            # Load existing catalog
            if self._schema_catalog_path.exists():
                data = json.loads(self._schema_catalog_path.read_text(encoding="utf-8"))
            else:
                data = {"schemas": []}

            # Check if schema already exists
            existing_names = {s["name"] for s in data.get("schemas", [])}
            if schema_name in existing_names:
                return  # Already exists

            # Add new schema
            new_schema = {
                "name": schema_name,
                "patterns": [pattern],
                "headers": headers,
                "delimiter": delimiter,
                "table": schema_name.lower(),
            }
            if column_types:
                new_schema["column_types"] = column_types
                new_schema["default_type"] = "VARCHAR(255)"
            data["schemas"].append(new_schema)

            # Save back to file
            self._schema_catalog_path.write_text(
                json.dumps(data, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )

            # Register in memory too
            self.register_schema(CSVSchema(
                name=schema_name,
                patterns=[pattern],
                headers=headers,
                delimiter=delimiter,
                table=schema_name.lower(),
            ))

        except Exception:
            pass  # Don't fail parsing if catalog save fails

    def can_parse(self, file_path: Path) -> bool:
        """Check if this parser can handle the file."""
        # Check extension
        if file_path.suffix.lower() in self.supported_extensions:
            return True

        # Check if matches a registered schema pattern
        if self.find_schema(file_path):
            return True

        return False

    def get_schema(self, file_path: Path) -> list[str]:
        """Get column names for a file."""
        schema = self.find_schema(file_path)
        if schema:
            return schema.headers

        # Try to infer from file header
        stream, preview = self._open_file(file_path)
        try:
            if not preview:
                raise SchemaNotFoundError(file_path)

            delimiter = detect_delimiter(preview, DELIMITERS)
            reader = csv.reader(io.StringIO(preview[0]), delimiter=delimiter)
            first_row = next(reader)

            if looks_like_header(first_row):
                return normalize_headers(first_row)

            raise SchemaNotFoundError(
                file_path,
                tried_patterns=[s.patterns[0] for s in self._schemas if s.patterns],
            )
        finally:
            stream.close()

    def parse(self, file_path: Path, **options) -> ParserResult:
        """Parse a CSV file.

        Args:
            file_path: Path to the CSV file.
            **options: Optional overrides:
                - delimiter: Override delimiter detection
                - headers: Override column names
                - encoding: Override encoding
                - skip_header: Skip first row even if it looks like data

        Returns:
            ParserResult with streaming records.
        """
        # Validate file exists
        if not file_path.exists():
            raise ParserError(f"File not found: {file_path}", file_path=file_path)

        # Get metadata
        metadata = FileMetadata.from_path(file_path)
        metadata.compute_checksum()

        # Find matching schema
        schema = self.find_schema(file_path)

        # Open file with encoding fallback
        stream, preview = self._open_file(
            file_path, options.get("encoding", self._default_encoding)
        )

        if not preview:
            stream.close()
            raise InvalidFormatError("File is empty", file_path=file_path)

        # Determine delimiter
        delimiter = options.get("delimiter")
        if not delimiter:
            delimiter = schema.delimiter if schema else detect_delimiter(preview, DELIMITERS)

        # Determine headers
        headers = options.get("headers")
        skip_header_row = False
        profiled_types = {}

        if headers:
            # User-provided headers
            headers = normalize_headers(headers)
        elif schema:
            # Use schema headers (normalized)
            headers = normalize_headers(schema.headers)
            # Check if file has header row that matches
            reader = csv.reader(io.StringIO(preview[0]), delimiter=delimiter)
            first_row = next(reader)
            if looks_like_header(first_row):
                detected = normalize_headers([c.strip() for c in first_row])
                # Verify column count matches (names may differ slightly)
                if len(detected) != len(headers):
                    stream.close()
                    raise HeaderMismatchError(
                        file_path, schema.name, headers, detected
                    )
                skip_header_row = True
        else:
            # Infer from file
            reader = csv.reader(io.StringIO(preview[0]), delimiter=delimiter)
            first_row = next(reader)
            if looks_like_header(first_row):
                headers = normalize_headers([c.strip() for c in first_row])
                skip_header_row = True

                # Profile column lengths from in-memory content (single read)
                stream.seek(0)
                file_content = stream.read()
                stream.seek(0)
                profiled_types = self._profile_column_lengths_from_content(
                    file_content, headers, delimiter, skip_header=True,
                )

                # Auto-register new schema if enabled
                if self._auto_register:
                    schema_name = extract_flow_token(file_path.stem).upper()
                    pattern = f"{schema_name}_*"
                    original_headers = [c.strip() for c in first_row]
                    self._save_schema_to_catalog(
                        schema_name=schema_name,
                        pattern=pattern,
                        headers=original_headers,
                        delimiter=delimiter,
                        column_types=profiled_types,
                    )
            else:
                # Generate column names
                headers = [f"column_{i+1}" for i in range(len(first_row))]
                # Profile from in-memory content
                stream.seek(0)
                file_content = stream.read()
                stream.seek(0)
                profiled_types = self._profile_column_lengths_from_content(
                    file_content, headers, delimiter, skip_header=False,
                )

        # Derive flow and table names
        flow_name = self._derive_flow_name(file_path, schema)
        table_name = sanitize_identifier(flow_name)

        # Create record iterator
        def record_generator() -> Iterator[dict[str, Any]]:
            # Reset stream to beginning
            stream.seek(0)
            reader = csv.reader(stream, delimiter=delimiter)

            if skip_header_row:
                next(reader, None)  # Skip header

            for line_num, row in enumerate(reader, start=2 if skip_header_row else 1):
                # Pad or truncate row to match headers
                if len(row) < len(headers):
                    row = row + [""] * (len(headers) - len(row))
                elif len(row) > len(headers):
                    # Only truncate if extra columns are empty
                    if not any(cell.strip() for cell in row[len(headers):]):
                        row = row[:len(headers)]

                record = dict(zip(headers, row))
                record["__line_number__"] = line_num
                yield record

            stream.close()

        # Determine column types - from schema or from profiling
        if schema and schema.column_types:
            col_types = schema.column_types
            def_type = schema.default_type
        elif not schema and profiled_types:
            col_types = profiled_types
            def_type = "VARCHAR(255)"
        else:
            col_types = {}
            def_type = "TEXT"

        return ParserResult(
            file_metadata=metadata,
            columns=headers,
            flow_name=flow_name,
            table_name=table_name,
            schema_name=schema.name if schema else None,
            delimiter=delimiter,
            encoding=stream.encoding,
            column_types=col_types,
            default_type=def_type,
            _records_iterator=record_generator(),
        )

    def _open_file(
        self, path: Path, encoding: str | None = None
    ) -> tuple[io.TextIOWrapper, list[str]]:
        """Open file with encoding fallback.

        Returns:
            Tuple of (file stream, preview lines).
        """
        encoding = encoding or self._default_encoding
        encodings = [encoding]
        if encoding.lower() == "utf-8":
            encodings.append(self._fallback_encoding)

        last_error: Exception | None = None

        for enc in encodings:
            try:
                stream = path.open("r", encoding=enc, newline="")
                preview: list[str] = []
                for _ in range(SAMPLE_LINES):
                    line = stream.readline()
                    if not line:
                        break
                    preview.append(line.rstrip("\r\n"))
                stream.seek(0)
                return stream, preview
            except UnicodeDecodeError as e:
                last_error = e
                if "stream" in locals():
                    stream.close()
                continue

        raise DecodingError(path, encoding, last_error)

    def _derive_flow_name(
        self, file_path: Path, schema: CSVSchema | None
    ) -> str:
        """Derive flow name from schema or filename."""
        if schema:
            return schema.table or schema.name
        return extract_flow_token(file_path.stem)

    def get_priority(self) -> int:
        """CSV parser has default priority."""
        return 0
