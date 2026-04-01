"""Parser registry for automatic file-to-parser routing.

The registry maintains a collection of parsers and routes files to the
appropriate parser based on file characteristics (extension, name pattern,
content inspection).
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Optional

from telecom_etl.exceptions import SchemaNotFoundError
from telecom_etl.parsers.base import BaseParser, ParserResult


class ParserRegistry:
    """Registry for managing and routing to file parsers.

    Parsers are checked in priority order (highest first). The first
    parser that reports it can handle a file is used.

    Example:
        registry = ParserRegistry()
        registry.register(CSVParser(schemas=[...]))
        registry.register(ASN1Parser(default_schema=...))

        result = registry.parse(Path("data.csv"))
    """

    def __init__(self):
        """Initialize an empty registry."""
        self._parsers: list[BaseParser] = []
        self._sorted = False

    def register(self, parser: BaseParser) -> None:
        """Register a parser with the registry.

        Args:
            parser: Parser instance to register.
        """
        self._parsers.append(parser)
        self._sorted = False

    def unregister(self, parser_name: str) -> bool:
        """Remove a parser by name.

        Args:
            parser_name: Name of the parser to remove.

        Returns:
            True if parser was found and removed.
        """
        for i, parser in enumerate(self._parsers):
            if parser.name == parser_name:
                self._parsers.pop(i)
                return True
        return False

    def _ensure_sorted(self) -> None:
        """Sort parsers by priority (descending)."""
        if not self._sorted:
            self._parsers.sort(key=lambda p: p.get_priority(), reverse=True)
            self._sorted = True

    def get_parser(self, file_path: Path) -> Optional[BaseParser]:
        """Find a parser that can handle the given file.

        Args:
            file_path: Path to the file.

        Returns:
            Matching parser or None.
        """
        self._ensure_sorted()
        for parser in self._parsers:
            if parser.can_parse(file_path):
                return parser
        return None

    def parse(self, file_path: Path, **options) -> ParserResult:
        """Parse a file using the appropriate parser.

        Finds the first parser that can handle the file and uses it.

        Args:
            file_path: Path to the file to parse.
            **options: Options passed to the parser.

        Returns:
            ParserResult from the selected parser.

        Raises:
            SchemaNotFoundError: If no parser can handle the file.
        """
        parser = self.get_parser(file_path)
        if parser is None:
            raise SchemaNotFoundError(
                file_path,
                tried_patterns=[p.name for p in self._parsers],
            )
        return parser.parse(file_path, **options)

    def get_schema(self, file_path: Path) -> list[str]:
        """Get column schema for a file.

        Args:
            file_path: Path to the file.

        Returns:
            List of column names.

        Raises:
            SchemaNotFoundError: If no parser can handle the file.
        """
        parser = self.get_parser(file_path)
        if parser is None:
            raise SchemaNotFoundError(file_path)
        return parser.get_schema(file_path)

    @property
    def parsers(self) -> list[BaseParser]:
        """Get list of registered parsers."""
        self._ensure_sorted()
        return self._parsers.copy()

    def __len__(self) -> int:
        return len(self._parsers)

    def __repr__(self) -> str:
        parser_names = [p.name for p in self._parsers]
        return f"ParserRegistry({parser_names})"


@lru_cache(maxsize=1)
def get_default_registry() -> ParserRegistry:
    """Get the default parser registry with standard parsers.

    Creates a registry with:
    - CSV parser (with schema catalog if present)
    - ABOIL parser
    - ASN.1 parser (auto-detect CDR type, no schema files required)

    Returns:
        Configured ParserRegistry instance.
    """
    from telecom_etl.parsers.aboil import ABOILParser
    from telecom_etl.parsers.asn1 import ASN1Parser
    from telecom_etl.parsers.csv import CSVParser

    registry = ParserRegistry()

    # Default paths (relative to working directory)
    schema_catalog = Path("ascii_schemas.json")

    # Register ABOIL parser (highest priority for ABOIL_ files)
    registry.register(ABOILParser())

    # Register ASN.1 parser (auto-detects CDR type from filename)
    registry.register(ASN1Parser())

    # Register CSV parser (lowest priority - catches most files)
    registry.register(
        CSVParser(
            schema_catalog_path=schema_catalog if schema_catalog.exists() else None,
        )
    )

    return registry


def create_registry_from_config(
    csv_schema_catalog: Path | None = None,
    asn1_cdr_type: str = "auto",
) -> ParserRegistry:
    """Create a parser registry with custom configuration.

    Args:
        csv_schema_catalog: Path to CSV schema catalog JSON.
        asn1_cdr_type: CDR type hint for ASN.1 parser ('ggsn', 'sgsn', 'msc', 'tap', 'auto').

    Returns:
        Configured ParserRegistry.
    """
    from telecom_etl.parsers.aboil import ABOILParser
    from telecom_etl.parsers.asn1 import ASN1Parser
    from telecom_etl.parsers.csv import CSVParser

    registry = ParserRegistry()

    # ABOIL parser
    registry.register(ABOILParser())

    # ASN.1 parser
    registry.register(ASN1Parser(cdr_type=asn1_cdr_type))

    # CSV parser
    registry.register(CSVParser(schema_catalog_path=csv_schema_catalog))

    return registry
