"""File collectors for various sources."""

from telecom_etl.collectors.base import BaseCollector, CollectedFile
from telecom_etl.collectors.ssh import SSHCollector
from telecom_etl.collectors.local import LocalCollector

__all__ = [
    "BaseCollector",
    "CollectedFile",
    "SSHCollector",
    "LocalCollector",
]
