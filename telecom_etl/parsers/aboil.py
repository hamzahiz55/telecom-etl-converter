"""ABOIL format parser for telecom subscriber data.

ABOIL files use a custom key=value block format:
    ND=123456789  NE=01-23-45  TAX=1
    TY=some_value
    CAT=category

Each block represents a subscriber record with:
- ND: Directory Number
- NE: Network Element
- TAX: Tax code
- TY: Type
- CAT: Category
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Iterator

from telecom_etl.exceptions import InvalidFormatError, ParserError
from telecom_etl.models import FileMetadata
from telecom_etl.parsers.base import BaseParser, ParserResult
from telecom_etl.utils import extract_date_token, sanitize_identifier


# Standard ABOIL columns
ABOIL_HEADERS = ["ND", "NE", "TAX", "TY", "CAT"]

# Pattern to match the main record line
MAIN_LINE_PATTERN = re.compile(r"ND=(\d+)\s+NE\s*=\s*([\d\-]+)\s+TAX\s*=\s*(\d+)")


class ABOILParser(BaseParser):
    """Parser for ABOIL subscriber data files."""

    @property
    def name(self) -> str:
        return "ABOIL Parser"

    @property
    def supported_extensions(self) -> tuple[str, ...]:
        return (".txt",)

    def can_parse(self, file_path: Path) -> bool:
        """Check if this is an ABOIL format file."""
        # Check filename prefix
        if file_path.name.upper().startswith("ABOIL"):
            return True

        # Could add content-based detection here if needed
        return False

    def get_schema(self, file_path: Path) -> list[str]:
        """Return standard ABOIL headers."""
        return ABOIL_HEADERS.copy()

    def parse(self, file_path: Path, **options) -> ParserResult:
        """Parse an ABOIL file.

        Args:
            file_path: Path to the ABOIL file.
            **options: Optional overrides:
                - encoding: File encoding (default: utf-8)

        Returns:
            ParserResult with streaming records.
        """
        if not file_path.exists():
            raise ParserError(f"File not found: {file_path}", file_path=file_path)

        # Get metadata
        metadata = FileMetadata.from_path(file_path)
        metadata.compute_checksum()

        # Read file content
        encoding = options.get("encoding", "utf-8")
        try:
            content = file_path.read_text(encoding=encoding, errors="ignore")
        except Exception as e:
            raise ParserError(f"Failed to read file: {e}", file_path=file_path)

        if not content.strip():
            raise InvalidFormatError("File is empty", file_path=file_path)

        # Parse blocks
        headers = ABOIL_HEADERS.copy()
        records = self._parse_blocks(content)

        if not records:
            raise InvalidFormatError(
                "No valid ABOIL records found",
                file_path=file_path,
                expected_format="ABOIL key=value blocks",
            )

        # Derive naming
        flow_name = "ABOIL"
        date_token = extract_date_token(file_path.stem)
        table_name = sanitize_identifier(
            f"{flow_name}_{date_token}" if date_token else flow_name
        )

        # Create iterator from parsed records
        def record_generator() -> Iterator[dict[str, Any]]:
            for idx, row in enumerate(records, start=1):
                record = dict(zip(headers, row))
                record["__line_number__"] = idx
                yield record

        return ParserResult(
            file_metadata=metadata,
            columns=headers,
            flow_name=flow_name,
            table_name=table_name,
            schema_name="aboil",
            date_token=date_token,
            encoding=encoding,
            total_rows=len(records),
            _records_iterator=record_generator(),
        )

    def _parse_blocks(self, content: str) -> list[list[str]]:
        """Parse ABOIL key=value blocks.

        Args:
            content: Full file content.

        Returns:
            List of record rows (each row is a list of values).
        """
        rows: list[list[str]] = []
        current: dict[str, str] = {}

        for line in content.splitlines():
            stripped = line.strip()
            if not stripped:
                continue

            # Check for main record line (ND=... NE=... TAX=...)
            match = MAIN_LINE_PATTERN.search(stripped)
            if match:
                # Save previous record if exists
                if current:
                    rows.append([current.get(h, "") for h in ABOIL_HEADERS])
                # Start new record
                current = {
                    "ND": match.group(1),
                    "NE": match.group(2),
                    "TAX": match.group(3),
                }
                continue

            # Check for TY= continuation
            if stripped.startswith("TY=") and current:
                current["TY"] = stripped.split("=", 1)[1].strip()
                continue

            # Check for CAT= continuation
            if stripped.startswith("CAT=") and current:
                current["CAT"] = stripped.split("=", 1)[1].strip()
                continue

        # Don't forget the last record
        if current:
            rows.append([current.get(h, "") for h in ABOIL_HEADERS])

        return rows

    def get_priority(self) -> int:
        """ABOIL parser has higher priority to match before generic CSV."""
        return 10
