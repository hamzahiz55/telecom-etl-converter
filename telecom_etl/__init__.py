"""Telecom ETL - High-performance data pipeline for telecom billing data.

This package provides tools for:
- Parsing ASN.1 encoded telecom billing files (TAP/RAP format)
- Processing delimited ASCII files (CSV, pipe-delimited, etc.)
- Bulk loading data into PostgreSQL
- Collecting files from remote servers via SSH
"""

__version__ = "1.0.0"
__author__ = "Telecom ETL Team"

from telecom_etl.exceptions import (
    TelecomETLError,
    ParserError,
    LoaderError,
    CollectorError,
    ConfigurationError,
)
from telecom_etl.models import (
    ParsedRecord,
    FileMetadata,
    ProcessingResult,
    CSVSchema,
    ASN1Schema,
)

__all__ = [
    # Version
    "__version__",
    # Exceptions
    "TelecomETLError",
    "ParserError",
    "LoaderError",
    "CollectorError",
    "ConfigurationError",
    # Models
    "ParsedRecord",
    "FileMetadata",
    "ProcessingResult",
    "CSVSchema",
    "ASN1Schema",
]
