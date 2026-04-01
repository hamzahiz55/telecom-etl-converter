"""Base collector interface for file retrieval."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterator, Optional

from telecom_etl.models import SourceConfig


@dataclass
class CollectedFile:
    """Represents a collected file."""

    source_name: str
    remote_path: str
    local_path: Path
    filename: str
    checksum: str = ""
    size_bytes: int = 0
    collected_at: datetime = field(default_factory=datetime.now)

    @property
    def key(self) -> str:
        """Unique identifier for state tracking."""
        return f"{self.source_name}::{self.remote_path}"


class BaseCollector(ABC):
    """Abstract base class for file collectors.

    Collectors are responsible for:
    1. Connecting to a data source
    2. Listing available files
    3. Downloading files to local staging
    4. Optionally moving/archiving remote files
    """

    @property
    @abstractmethod
    def name(self) -> str:
        """Collector name."""
        pass

    @abstractmethod
    def connect(self, source: SourceConfig) -> None:
        """Establish connection to the source.

        Args:
            source: Source configuration.
        """
        pass

    @abstractmethod
    def disconnect(self) -> None:
        """Close connection to the source."""
        pass

    @abstractmethod
    def list_files(self, source: SourceConfig) -> Iterator[str]:
        """List available files at the source.

        Args:
            source: Source configuration.

        Yields:
            Remote file paths.
        """
        pass

    @abstractmethod
    def download_file(
        self,
        source: SourceConfig,
        remote_path: str,
        local_dir: Path,
    ) -> CollectedFile:
        """Download a file from the source.

        Args:
            source: Source configuration.
            remote_path: Path on the remote source.
            local_dir: Local directory to save to.

        Returns:
            CollectedFile with download details.
        """
        pass

    def move_file(
        self,
        source: SourceConfig,
        remote_path: str,
        destination: str,
    ) -> bool:
        """Move/archive a file on the remote source.

        Args:
            source: Source configuration.
            remote_path: Current file path.
            destination: New file path.

        Returns:
            True if successful.
        """
        return False

    def collect(
        self,
        source: SourceConfig,
        staging_dir: Path,
        skip_existing: set[str] | None = None,
    ) -> Iterator[CollectedFile]:
        """Collect all matching files from a source.

        Args:
            source: Source configuration.
            staging_dir: Local staging directory.
            skip_existing: Set of already-processed file keys.

        Yields:
            CollectedFile for each downloaded file.
        """
        import fnmatch

        skip_existing = skip_existing or set()
        local_dir = staging_dir / source.staging_dir_name
        local_dir.mkdir(parents=True, exist_ok=True)

        try:
            self.connect(source)

            for remote_path in self.list_files(source):
                filename = Path(remote_path).name

                # Check pattern match
                if not any(
                    fnmatch.fnmatch(filename, pattern)
                    for pattern in source.patterns
                ):
                    continue

                # Check if already processed
                key = f"{source.name}::{remote_path}"
                if key in skip_existing:
                    continue

                # Download file
                try:
                    collected = self.download_file(source, remote_path, local_dir)
                    yield collected

                    # Move file if configured
                    if source.move_to:
                        dest = f"{source.move_to.rstrip('/')}/{filename}"
                        self.move_file(source, remote_path, dest)

                except Exception as e:
                    # Log and continue
                    import logging
                    logging.getLogger(__name__).error(
                        f"Failed to download {remote_path}: {e}"
                    )
                    continue

        finally:
            self.disconnect()

    def __enter__(self) -> "BaseCollector":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.disconnect()
