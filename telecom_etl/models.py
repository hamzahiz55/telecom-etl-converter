"""Data models for the Telecom ETL pipeline.

Uses Pydantic for validation and serialization of all data structures
flowing through the pipeline.
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Iterator, Literal, Optional

from pydantic import BaseModel, Field, computed_field, field_validator


class ProcessingStatus(str, Enum):
    """Status of file processing."""

    PENDING = "pending"
    DOWNLOADING = "downloading"
    DOWNLOADED = "downloaded"
    PARSING = "parsing"
    LOADING = "loading"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"


class FileMetadata(BaseModel):
    """Metadata about a file being processed."""

    filename: str
    file_path: Path
    size_bytes: int = 0
    checksum: str = ""
    created_at: datetime = Field(default_factory=datetime.now)
    source_name: Optional[str] = None
    remote_path: Optional[str] = None

    @classmethod
    def from_path(cls, path: Path, source_name: Optional[str] = None) -> "FileMetadata":
        """Create metadata from a local file path."""
        stat = path.stat() if path.exists() else None
        return cls(
            filename=path.name,
            file_path=path,
            size_bytes=stat.st_size if stat else 0,
            source_name=source_name,
        )

    def compute_checksum(self, algorithm: str = "sha256") -> str:
        """Compute and store file checksum."""
        if not self.file_path.exists():
            return ""
        hasher = hashlib.new(algorithm)
        with self.file_path.open("rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                hasher.update(chunk)
        self.checksum = hasher.hexdigest()
        return self.checksum


class CSVSchema(BaseModel):
    """Schema definition for CSV/delimited files."""

    name: str
    patterns: list[str]
    headers: list[str]
    delimiter: Literal[",", ";", "|"] = ","
    table: Optional[str] = None
    encoding: str = "utf-8"
    skip_header: bool = False
    quote_char: str = '"'
    escape_char: Optional[str] = None
    column_types: dict[str, str] = {}
    default_type: str = "VARCHAR(255)"

    @computed_field
    @property
    def column_count(self) -> int:
        return len(self.headers)

    @computed_field
    @property
    def target_table(self) -> str:
        """Get target table name (explicit or derived from schema name)."""
        return self.table or self.name.lower().replace("-", "_")

    def matches(self, filename: str) -> bool:
        """Check if filename matches any of this schema's patterns."""
        import fnmatch

        return any(fnmatch.fnmatch(filename, pattern) for pattern in self.patterns)


class ASN1Schema(BaseModel):
    """Schema definition for ASN.1 encoded files."""

    name: str
    schema_file: Path
    patterns: list[str]
    encoding_rule: Literal["ber", "der", "cer", "per", "uper"] = "ber"
    top_level_type: Optional[str] = None
    table: Optional[str] = None

    def matches(self, filename: str) -> bool:
        """Check if filename matches any of this schema's patterns."""
        import fnmatch

        return any(fnmatch.fnmatch(filename, pattern) for pattern in self.patterns)


class ParsedRecord(BaseModel):
    """A single parsed record from a file."""

    data: dict[str, Any]
    line_number: Optional[int] = None
    raw_line: Optional[str] = None

    model_config = {"extra": "allow"}


class ParsedBatch(BaseModel):
    """A batch of parsed records ready for loading."""

    records: list[dict[str, Any]]
    columns: list[str]
    metadata: FileMetadata
    flow_name: str
    table_name: str
    schema_name: Optional[str] = None
    date_token: Optional[str] = None

    @computed_field
    @property
    def record_count(self) -> int:
        return len(self.records)

    def iter_rows(self) -> Iterator[tuple[Any, ...]]:
        """Iterate over records as tuples in column order."""
        for record in self.records:
            yield tuple(record.get(col, "") for col in self.columns)


class ProcessingResult(BaseModel):
    """Result of processing a single file."""

    file_metadata: FileMetadata
    status: ProcessingStatus
    flow_name: Optional[str] = None
    table_name: Optional[str] = None
    rows_processed: int = 0
    rows_loaded: int = 0
    started_at: datetime = Field(default_factory=datetime.now)
    completed_at: Optional[datetime] = None
    error_message: Optional[str] = None
    error_details: Optional[dict[str, Any]] = None

    @computed_field
    @property
    def duration_seconds(self) -> Optional[float]:
        if self.completed_at:
            return (self.completed_at - self.started_at).total_seconds()
        return None

    @computed_field
    @property
    def rows_per_second(self) -> Optional[float]:
        if self.duration_seconds and self.duration_seconds > 0:
            return self.rows_loaded / self.duration_seconds
        return None

    def mark_completed(self, rows_loaded: int) -> None:
        """Mark processing as completed."""
        self.status = ProcessingStatus.COMPLETED
        self.rows_loaded = rows_loaded
        self.completed_at = datetime.now()

    def mark_failed(self, error: Exception) -> None:
        """Mark processing as failed."""
        self.status = ProcessingStatus.FAILED
        self.error_message = str(error)
        self.completed_at = datetime.now()
        if hasattr(error, "details"):
            self.error_details = error.details


class SourceConfig(BaseModel):
    """Configuration for a remote file source."""

    name: str
    host: str
    username: str
    remote_path: str
    patterns: list[str]
    port: int = 22
    password: Optional[str] = None
    key_path: Optional[Path] = None
    move_to: Optional[str] = None
    staging_subdir: Optional[str] = None
    converter_args: list[str] = Field(default_factory=list)
    skip_checksum: bool = False
    enabled: bool = True

    @field_validator("patterns")
    @classmethod
    def validate_patterns(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("At least one pattern is required")
        return v

    @computed_field
    @property
    def staging_dir_name(self) -> str:
        """Get the staging subdirectory name."""
        return self.staging_subdir or self.name


class CollectorState(BaseModel):
    """State entry for a collected file."""

    source_name: str
    remote_path: str
    status: ProcessingStatus
    checksum: str = ""
    downloaded_at: Optional[datetime] = None
    converted_at: Optional[datetime] = None
    error_message: Optional[str] = None

    @computed_field
    @property
    def key(self) -> str:
        """Unique key for this state entry."""
        return f"{self.source_name}::{self.remote_path}"


class PipelineStats(BaseModel):
    """Statistics for a pipeline run."""

    started_at: datetime = Field(default_factory=datetime.now)
    completed_at: Optional[datetime] = None
    files_processed: int = 0
    files_succeeded: int = 0
    files_failed: int = 0
    files_skipped: int = 0
    total_rows_loaded: int = 0
    tables_loaded: list[str] = Field(default_factory=list)
    errors: list[dict[str, Any]] = Field(default_factory=list)

    @computed_field
    @property
    def duration_seconds(self) -> Optional[float]:
        if self.completed_at:
            return (self.completed_at - self.started_at).total_seconds()
        return None

    @computed_field
    @property
    def success_rate(self) -> float:
        total = self.files_succeeded + self.files_failed
        if total == 0:
            return 0.0
        return self.files_succeeded / total

    def record_success(self, rows: int, table_name: str | None = None) -> None:
        """Record a successful file processing."""
        self.files_processed += 1
        self.files_succeeded += 1
        self.total_rows_loaded += rows
        if table_name and table_name not in self.tables_loaded:
            self.tables_loaded.append(table_name)

    def record_failure(self, error: str, details: Optional[dict] = None) -> None:
        """Record a failed file processing."""
        self.files_processed += 1
        self.files_failed += 1
        self.errors.append({"error": error, "details": details or {}})

    def record_skip(self) -> None:
        """Record a skipped file."""
        self.files_processed += 1
        self.files_skipped += 1

    def finalize(self) -> None:
        """Mark the pipeline run as complete."""
        self.completed_at = datetime.now()
