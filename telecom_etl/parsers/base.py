"""Base parser interface for all file formats.

All parsers must implement this interface to be usable in the pipeline.
The design emphasizes streaming for memory efficiency with large files.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Optional

from telecom_etl.models import FileMetadata


@dataclass
class ParserResult:
    """Result of parsing a file.

    Contains metadata about the parsing operation and provides
    an iterator for streaming records.
    """

    file_metadata: FileMetadata
    columns: list[str]
    flow_name: str
    table_name: str
    schema_name: Optional[str] = None
    delimiter: Optional[str] = None
    encoding: str = "utf-8"
    total_rows: int = 0
    column_types: dict[str, str] = field(default_factory=dict)
    default_type: str = "TEXT"
    _records_iterator: Optional[Iterator[dict[str, Any]]] = field(
        default=None, repr=False
    )

    def iter_records(self) -> Iterator[dict[str, Any]]:
        """Iterate over parsed records.

        Each record is a dictionary mapping column names to values.
        This is a streaming operation - records are parsed on-demand.

        Yields:
            Dictionary containing column name to value mappings.
        """
        if self._records_iterator is None:
            return iter([])
        return self._records_iterator

    def iter_rows(self) -> Iterator[tuple[Any, ...]]:
        """Iterate over records as tuples in column order.

        Useful for bulk database operations that need positional values.

        Yields:
            Tuple of values in column order.
        """
        for record in self.iter_records():
            yield tuple(record.get(col, "") for col in self.columns)


class BaseParser(ABC):
    """Abstract base class for all file parsers.

    Parsers are responsible for:
    1. Detecting if they can handle a given file
    2. Determining the schema (column names) for the file
    3. Streaming parsed records

    Subclasses must implement:
    - can_parse(): File type detection
    - parse(): Main parsing logic
    - get_schema(): Schema/column extraction
    """

    @property
    @abstractmethod
    def name(self) -> str:
        """Human-readable parser name."""
        pass

    @property
    @abstractmethod
    def supported_extensions(self) -> tuple[str, ...]:
        """File extensions this parser can handle."""
        pass

    @abstractmethod
    def can_parse(self, file_path: Path) -> bool:
        """Check if this parser can handle the given file.

        This method should be fast as it may be called for many files
        during routing. Avoid reading file contents if possible.

        Args:
            file_path: Path to the file to check.

        Returns:
            True if this parser can handle the file.
        """
        pass

    @abstractmethod
    def parse(self, file_path: Path, **options) -> ParserResult:
        """Parse a file and return a result with streaming records.

        The returned ParserResult contains metadata and an iterator
        for records. Records are parsed lazily for memory efficiency.

        Args:
            file_path: Path to the file to parse.
            **options: Parser-specific options.

        Returns:
            ParserResult containing metadata and record iterator.

        Raises:
            ParserError: If parsing fails.
        """
        pass

    @abstractmethod
    def get_schema(self, file_path: Path) -> list[str]:
        """Extract column names from a file.

        This may involve reading the file header or matching against
        a schema catalog.

        Args:
            file_path: Path to the file.

        Returns:
            List of column names.

        Raises:
            SchemaNotFoundError: If schema cannot be determined.
        """
        pass

    def get_priority(self) -> int:
        """Get parser priority for routing (higher = checked first).

        Override this to adjust parser precedence in the registry.
        Default is 0.
        """
        return 0


class SchemaAwareParser(BaseParser):
    """Base class for parsers that use a schema catalog.

    Provides common functionality for matching files to predefined schemas.
    """

    def __init__(self, schemas: list[Any] | None = None):
        """Initialize with optional schema list.

        Args:
            schemas: List of schema definitions to match against.
        """
        self._schemas = schemas or []

    @property
    def schemas(self) -> list[Any]:
        """Get registered schemas."""
        return self._schemas

    def register_schema(self, schema: Any) -> None:
        """Register a new schema definition.

        Args:
            schema: Schema definition to register.
        """
        self._schemas.append(schema)

    def find_schema(self, file_path: Path) -> Optional[Any]:
        """Find a matching schema for a file.

        Args:
            file_path: Path to match against schemas.

        Returns:
            Matching schema or None.
        """
        filename = file_path.name
        for schema in self._schemas:
            if hasattr(schema, "matches") and schema.matches(filename):
                return schema
        return None
