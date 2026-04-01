"""Custom exceptions for the Telecom ETL pipeline.

Exception hierarchy:
    TelecomETLError (base)
    ├── ConfigurationError
    ├── ParserError
    │   ├── SchemaNotFoundError
    │   ├── InvalidFormatError
    │   └── DecodingError
    ├── LoaderError
    │   ├── ConnectionError
    │   ├── SchemaError
    │   └── BulkLoadError
    └── CollectorError
        ├── SSHConnectionError
        ├── DownloadError
        └── StateError
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional


class TelecomETLError(Exception):
    """Base exception for all Telecom ETL errors."""

    def __init__(self, message: str, details: Optional[dict] = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}

    def __str__(self) -> str:
        if self.details:
            detail_str = ", ".join(f"{k}={v}" for k, v in self.details.items())
            return f"{self.message} ({detail_str})"
        return self.message


# Configuration Errors
class ConfigurationError(TelecomETLError):
    """Raised when configuration is invalid or missing."""

    pass


# Parser Errors
class ParserError(TelecomETLError):
    """Base exception for parser-related errors."""

    def __init__(
        self,
        message: str,
        file_path: Optional[Path] = None,
        line_number: Optional[int] = None,
        details: Optional[dict] = None,
    ):
        details = details or {}
        if file_path:
            details["file"] = str(file_path)
        if line_number:
            details["line"] = line_number
        super().__init__(message, details)
        self.file_path = file_path
        self.line_number = line_number


class SchemaNotFoundError(ParserError):
    """Raised when no matching schema is found for a file."""

    def __init__(self, file_path: Path, tried_patterns: Optional[list[str]] = None):
        details = {}
        if tried_patterns:
            details["tried_patterns"] = tried_patterns
        super().__init__(
            f"No schema found for file '{file_path.name}'",
            file_path=file_path,
            details=details,
        )


class InvalidFormatError(ParserError):
    """Raised when file format is invalid or unsupported."""

    def __init__(
        self,
        message: str,
        file_path: Optional[Path] = None,
        expected_format: Optional[str] = None,
        actual_format: Optional[str] = None,
    ):
        details = {}
        if expected_format:
            details["expected"] = expected_format
        if actual_format:
            details["actual"] = actual_format
        super().__init__(message, file_path=file_path, details=details)


class DecodingError(ParserError):
    """Raised when file content cannot be decoded."""

    def __init__(
        self,
        file_path: Path,
        encoding: str,
        original_error: Optional[Exception] = None,
    ):
        details = {"encoding": encoding}
        if original_error:
            details["original_error"] = str(original_error)
        super().__init__(
            f"Failed to decode file with encoding '{encoding}'",
            file_path=file_path,
            details=details,
        )
        self.encoding = encoding
        self.original_error = original_error


class HeaderMismatchError(ParserError):
    """Raised when detected headers don't match schema definition."""

    def __init__(
        self,
        file_path: Path,
        schema_name: str,
        expected_headers: list[str],
        actual_headers: list[str],
    ):
        super().__init__(
            f"Header mismatch for schema '{schema_name}'",
            file_path=file_path,
            details={
                "schema": schema_name,
                "expected_count": len(expected_headers),
                "actual_count": len(actual_headers),
            },
        )
        self.schema_name = schema_name
        self.expected_headers = expected_headers
        self.actual_headers = actual_headers


# Loader Errors
class LoaderError(TelecomETLError):
    """Base exception for loader-related errors."""

    def __init__(
        self,
        message: str,
        table: Optional[str] = None,
        details: Optional[dict] = None,
    ):
        details = details or {}
        if table:
            details["table"] = table
        super().__init__(message, details)
        self.table = table


class DatabaseConnectionError(LoaderError):
    """Raised when database connection fails."""

    def __init__(
        self,
        host: str,
        port: int,
        database: str,
        original_error: Optional[Exception] = None,
    ):
        details = {"host": host, "port": port, "database": database}
        if original_error:
            details["original_error"] = str(original_error)
        super().__init__("Failed to connect to database", details=details)
        self.host = host
        self.port = port
        self.database = database
        self.original_error = original_error


class SchemaError(LoaderError):
    """Raised when table schema operations fail."""

    def __init__(
        self,
        message: str,
        table: str,
        operation: str,
        original_error: Optional[Exception] = None,
    ):
        details = {"operation": operation}
        if original_error:
            details["original_error"] = str(original_error)
        super().__init__(message, table=table, details=details)
        self.operation = operation
        self.original_error = original_error


class BulkLoadError(LoaderError):
    """Raised when bulk data loading fails."""

    def __init__(
        self,
        table: str,
        rows_attempted: int,
        rows_loaded: int,
        original_error: Optional[Exception] = None,
    ):
        details = {
            "rows_attempted": rows_attempted,
            "rows_loaded": rows_loaded,
        }
        if original_error:
            details["original_error"] = str(original_error)
        super().__init__(
            f"Bulk load failed: {rows_loaded}/{rows_attempted} rows loaded",
            table=table,
            details=details,
        )
        self.rows_attempted = rows_attempted
        self.rows_loaded = rows_loaded
        self.original_error = original_error


class DuplicateFileError(LoaderError):
    """Raised when attempting to load an already processed file."""

    def __init__(self, filename: str, table: str):
        super().__init__(
            f"File '{filename}' already exists in table",
            table=table,
            details={"filename": filename},
        )
        self.filename = filename


# Collector Errors
class CollectorError(TelecomETLError):
    """Base exception for collector-related errors."""

    def __init__(
        self,
        message: str,
        source_name: Optional[str] = None,
        details: Optional[dict] = None,
    ):
        details = details or {}
        if source_name:
            details["source"] = source_name
        super().__init__(message, details)
        self.source_name = source_name


class SSHConnectionError(CollectorError):
    """Raised when SSH connection fails."""

    def __init__(
        self,
        host: str,
        port: int,
        username: str,
        source_name: Optional[str] = None,
        original_error: Optional[Exception] = None,
    ):
        details = {"host": host, "port": port, "username": username}
        if original_error:
            details["original_error"] = str(original_error)
        super().__init__(
            f"SSH connection failed to {host}:{port}",
            source_name=source_name,
            details=details,
        )
        self.host = host
        self.port = port
        self.username = username
        self.original_error = original_error


class DownloadError(CollectorError):
    """Raised when file download fails."""

    def __init__(
        self,
        remote_path: str,
        local_path: Path,
        source_name: Optional[str] = None,
        original_error: Optional[Exception] = None,
    ):
        details = {"remote_path": remote_path, "local_path": str(local_path)}
        if original_error:
            details["original_error"] = str(original_error)
        super().__init__(
            f"Download failed for '{remote_path}'",
            source_name=source_name,
            details=details,
        )
        self.remote_path = remote_path
        self.local_path = local_path
        self.original_error = original_error


class StateError(CollectorError):
    """Raised when state management fails."""

    def __init__(
        self,
        message: str,
        state_file: Path,
        original_error: Optional[Exception] = None,
    ):
        details = {"state_file": str(state_file)}
        if original_error:
            details["original_error"] = str(original_error)
        super().__init__(message, details=details)
        self.state_file = state_file
        self.original_error = original_error
