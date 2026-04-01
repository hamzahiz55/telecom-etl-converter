"""Local filesystem collector.

Collects files from local directories, useful for:
- Testing without SSH
- Processing files already on disk
- Monitoring local drop directories
"""

from __future__ import annotations

import hashlib
import logging
import shutil
from pathlib import Path
from typing import Iterator

from telecom_etl.collectors.base import BaseCollector, CollectedFile
from telecom_etl.exceptions import DownloadError
from telecom_etl.models import SourceConfig


logger = logging.getLogger(__name__)


class LocalCollector(BaseCollector):
    """Collector for local filesystem directories."""

    def __init__(self, copy_files: bool = True):
        """Initialize local collector.

        Args:
            copy_files: If True, copy files to staging.
                       If False, just reference the original path.
        """
        self._copy_files = copy_files

    @property
    def name(self) -> str:
        return "Local Filesystem Collector"

    def connect(self, source: SourceConfig) -> None:
        """Validate source directory exists.

        For local collector, 'remote_path' is actually a local path.
        """
        path = Path(source.remote_path)
        if not path.exists():
            raise FileNotFoundError(f"Source directory not found: {path}")
        if not path.is_dir():
            raise NotADirectoryError(f"Source path is not a directory: {path}")
        logger.info(f"Connected to local path: {path}")

    def disconnect(self) -> None:
        """No-op for local collector."""
        pass

    def list_files(self, source: SourceConfig) -> Iterator[str]:
        """List files in the local directory.

        Args:
            source: Source configuration.

        Yields:
            File paths as strings.
        """
        path = Path(source.remote_path)
        for entry in path.iterdir():
            if entry.is_file():
                yield str(entry)

    def download_file(
        self,
        source: SourceConfig,
        remote_path: str,
        local_dir: Path,
    ) -> CollectedFile:
        """Copy or reference a local file.

        Args:
            source: Source configuration.
            remote_path: Source file path.
            local_dir: Staging directory.

        Returns:
            CollectedFile with file details.
        """
        source_path = Path(remote_path)
        filename = source_path.name

        if self._copy_files:
            local_path = local_dir / filename
            logger.info(f"Copying {source_path} -> {local_path}")

            try:
                shutil.copy2(source_path, local_path)
            except Exception as e:
                raise DownloadError(
                    remote_path=remote_path,
                    local_path=local_path,
                    source_name=source.name,
                    original_error=e,
                )
        else:
            local_path = source_path

        # Calculate checksum
        checksum = ""
        if not source.skip_checksum:
            hasher = hashlib.sha256()
            with local_path.open("rb") as f:
                for chunk in iter(lambda: f.read(262144), b""):
                    hasher.update(chunk)
            checksum = hasher.hexdigest()

        return CollectedFile(
            source_name=source.name,
            remote_path=remote_path,
            local_path=local_path,
            filename=filename,
            checksum=checksum,
            size_bytes=local_path.stat().st_size,
        )

    def move_file(
        self,
        source: SourceConfig,
        remote_path: str,
        destination: str,
    ) -> bool:
        """Move a file to archive location.

        Args:
            source: Source configuration.
            remote_path: Current file path.
            destination: New file path.

        Returns:
            True if successful.
        """
        try:
            source_path = Path(remote_path)
            dest_path = Path(destination)
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source_path), str(dest_path))
            logger.info(f"Moved {source_path} -> {dest_path}")
            return True
        except Exception as e:
            logger.warning(f"Failed to move {remote_path}: {e}")
            return False
