"""SSH/SFTP collector for remote file retrieval.

Features:
- Secure file transfer over SSH
- Password and key-based authentication
- Streaming downloads with checksum calculation
- Optional file archiving after download
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Iterator, Optional

from telecom_etl.collectors.base import BaseCollector, CollectedFile
from telecom_etl.exceptions import DownloadError, SSHConnectionError
from telecom_etl.models import SourceConfig


logger = logging.getLogger(__name__)


class SSHCollector(BaseCollector):
    """Collector for files over SSH/SFTP."""

    def __init__(
        self,
        timeout: int = 30,
        chunk_size: int = 262144,  # 256KB
    ):
        """Initialize SSH collector.

        Args:
            timeout: Connection timeout in seconds.
            chunk_size: Download chunk size in bytes.
        """
        self._timeout = timeout
        self._chunk_size = chunk_size
        self._ssh = None
        self._sftp = None
        self._paramiko = None

    def _get_paramiko(self):
        """Lazy import paramiko."""
        if self._paramiko is None:
            try:
                import paramiko
                self._paramiko = paramiko
            except ImportError as e:
                raise ImportError(
                    "paramiko is required for SSH collection. "
                    "Install with: pip install paramiko"
                ) from e
        return self._paramiko

    @property
    def name(self) -> str:
        return "SSH/SFTP Collector"

    def connect(self, source: SourceConfig) -> None:
        """Connect to SSH server.

        Args:
            source: Source configuration with connection details.
        """
        paramiko = self._get_paramiko()

        try:
            self._ssh = paramiko.SSHClient()
            self._ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())

            self._ssh.connect(
                hostname=source.host,
                port=source.port,
                username=source.username,
                password=source.password,
                key_filename=str(source.key_path) if source.key_path else None,
                look_for_keys=source.key_path is None,
                allow_agent=True,
                timeout=self._timeout,
            )

            self._sftp = self._ssh.open_sftp()
            logger.info(f"Connected to {source.host}:{source.port}")

        except Exception as e:
            self.disconnect()
            raise SSHConnectionError(
                host=source.host,
                port=source.port,
                username=source.username,
                source_name=source.name,
                original_error=e,
            )

    def disconnect(self) -> None:
        """Close SSH connection."""
        if self._sftp is not None:
            try:
                self._sftp.close()
            except Exception:
                pass
            self._sftp = None

        if self._ssh is not None:
            try:
                self._ssh.close()
            except Exception:
                pass
            self._ssh = None

    def list_files(self, source: SourceConfig) -> Iterator[str]:
        """List files in the remote directory.

        Args:
            source: Source configuration.

        Yields:
            Full remote paths for each file.
        """
        if self._sftp is None:
            self.connect(source)

        try:
            entries = self._sftp.listdir(source.remote_path)
            base_path = source.remote_path.rstrip("/")

            for entry in entries:
                full_path = f"{base_path}/{entry}"
                # Check if it's a file (not directory)
                try:
                    stat = self._sftp.stat(full_path)
                    # S_ISREG check for regular file
                    import stat as stat_module
                    if stat_module.S_ISREG(stat.st_mode):
                        yield full_path
                except Exception:
                    continue

        except Exception as e:
            logger.error(f"Failed to list files at {source.remote_path}: {e}")
            raise

    def download_file(
        self,
        source: SourceConfig,
        remote_path: str,
        local_dir: Path,
    ) -> CollectedFile:
        """Download a file via SFTP.

        Args:
            source: Source configuration.
            remote_path: Full remote file path.
            local_dir: Local directory to save to.

        Returns:
            CollectedFile with download details.
        """
        if self._sftp is None:
            self.connect(source)

        filename = Path(remote_path).name
        local_path = local_dir / filename
        hasher = hashlib.sha256() if not source.skip_checksum else None

        logger.info(f"Downloading {source.name}:{remote_path} -> {local_path}")

        try:
            with self._sftp.open(remote_path, "rb") as remote_file:
                with local_path.open("wb") as local_file:
                    total_bytes = 0
                    while True:
                        chunk = remote_file.read(self._chunk_size)
                        if not chunk:
                            break
                        local_file.write(chunk)
                        if hasher:
                            hasher.update(chunk)
                        total_bytes += len(chunk)

            checksum = hasher.hexdigest() if hasher else ""

            return CollectedFile(
                source_name=source.name,
                remote_path=remote_path,
                local_path=local_path,
                filename=filename,
                checksum=checksum,
                size_bytes=total_bytes,
            )

        except Exception as e:
            # Clean up partial download
            if local_path.exists():
                local_path.unlink()
            raise DownloadError(
                remote_path=remote_path,
                local_path=local_path,
                source_name=source.name,
                original_error=e,
            )

    def move_file(
        self,
        source: SourceConfig,
        remote_path: str,
        destination: str,
    ) -> bool:
        """Move a file on the remote server.

        Args:
            source: Source configuration.
            remote_path: Current file path.
            destination: New file path.

        Returns:
            True if successful.
        """
        if self._sftp is None:
            return False

        try:
            self._sftp.rename(remote_path, destination)
            logger.info(f"Moved {remote_path} -> {destination}")
            return True
        except Exception as e:
            logger.warning(f"Failed to move {remote_path}: {e}")
            return False
