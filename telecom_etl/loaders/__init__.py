"""Data loaders for various output formats."""

from telecom_etl.loaders.base import BaseLoader, LoadResult
from telecom_etl.loaders.postgres import PostgresLoader

__all__ = [
    "BaseLoader",
    "LoadResult",
    "PostgresLoader",
]
