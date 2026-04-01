"""Base loader interface for data output."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, Optional


@dataclass
class LoadResult:
    """Result of a load operation."""

    table_name: str
    rows_loaded: int
    started_at: datetime = field(default_factory=datetime.now)
    completed_at: Optional[datetime] = None
    error: Optional[str] = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def duration_seconds(self) -> Optional[float]:
        if self.completed_at:
            return (self.completed_at - self.started_at).total_seconds()
        return None

    @property
    def rows_per_second(self) -> Optional[float]:
        duration = self.duration_seconds
        if duration and duration > 0:
            return self.rows_loaded / duration
        return None

    @property
    def success(self) -> bool:
        return self.error is None

    def finalize(self, rows_loaded: int) -> None:
        """Mark the load as complete."""
        self.rows_loaded = rows_loaded
        self.completed_at = datetime.now()

    def fail(self, error: str) -> None:
        """Mark the load as failed."""
        self.error = error
        self.completed_at = datetime.now()


class BaseLoader(ABC):
    """Abstract base class for data loaders.

    Loaders are responsible for writing parsed records to a destination
    (database, file, etc.).
    """

    @property
    @abstractmethod
    def name(self) -> str:
        """Human-readable loader name."""
        pass

    @abstractmethod
    def load(
        self,
        records: Iterator[dict[str, Any]],
        table_name: str,
        columns: list[str],
        **options,
    ) -> LoadResult:
        """Load records to the destination.

        Args:
            records: Iterator of record dictionaries.
            table_name: Target table/file name.
            columns: Column names in order.
            **options: Loader-specific options.

        Returns:
            LoadResult with load statistics.
        """
        pass

    @abstractmethod
    def file_exists(self, table_name: str, filename: str) -> bool:
        """Check if a file has already been loaded.

        Args:
            table_name: Target table/file name.
            filename: Source filename to check.

        Returns:
            True if file has been loaded.
        """
        pass

    def close(self) -> None:
        """Release any resources held by the loader."""
        pass

    def __enter__(self) -> "BaseLoader":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()
