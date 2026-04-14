"""Main pipeline engine for orchestrating file processing.

The engine coordinates:
1. File discovery and routing
2. Parallel parsing
3. Bulk loading to database
4. Progress tracking and error handling
"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterator, Optional

from config.settings import Settings, get_settings
from telecom_etl.database.pool import DatabasePool, get_pool
from telecom_etl.exceptions import DuplicateFileError, ParserError, TelecomETLError
from telecom_etl.loaders.base import LoadResult
from telecom_etl.loaders.postgres import PostgresLoader
from telecom_etl.models import (
    FileMetadata,
    PipelineStats,
    ProcessingResult,
    ProcessingStatus,
)
from telecom_etl.parsers.base import ParserResult
from telecom_etl.parsers.registry import ParserRegistry, get_default_registry
from telecom_etl.pipeline.worker import WorkerPool


logger = logging.getLogger(__name__)


class PipelineEngine:
    """Main orchestrator for file processing pipeline.

    Coordinates parsing, loading, and parallel execution.

    Example:
        engine = PipelineEngine()
        stats = engine.process_files([
            Path("data1.csv"),
            Path("data2.csv"),
        ])
        print(f"Processed {stats.files_processed} files")
    """

    def __init__(
        self,
        settings: Settings | None = None,
        parser_registry: ParserRegistry | None = None,
        db_pool: DatabasePool | None = None,
    ):
        """Initialize the pipeline engine.

        Args:
            settings: Application settings (uses defaults if not provided).
            parser_registry: Parser registry (uses defaults if not provided).
            db_pool: Database pool (creates new if not provided).
        """
        self._settings = settings or get_settings()
        self._registry = parser_registry or get_default_registry()
        self._pool = db_pool
        self._loader: Optional[PostgresLoader] = None
        self._stats: Optional[PipelineStats] = None

    def _get_pool(self) -> DatabasePool:
        """Get or create database pool."""
        if self._pool is None:
            self._pool = get_pool(self._settings.db)
        return self._pool

    def warmup(self) -> None:
        """Pre-establish database connection to avoid cold-start latency."""
        pool = self._get_pool()
        try:
            with pool.connection() as conn:
                conn.execute("SELECT 1")
        except Exception:
            pass

    def _get_loader(self) -> PostgresLoader:
        """Get or create loader."""
        if self._loader is None:
            self._loader = PostgresLoader(
                pool=self._get_pool(),
                schema_name=self._settings.db.schema_name,
                batch_size=self._settings.processing.batch_size,
                durability=self._settings.processing.durability,
            )
        return self._loader

    def process_file(self, file_path: Path, **options) -> ProcessingResult:
        """Process a single file.

        Args:
            file_path: Path to the file.
            **options: Processing options.

        Returns:
            ProcessingResult with status and statistics.
        """
        metadata = FileMetadata.from_path(file_path)
        result = ProcessingResult(
            file_metadata=metadata,
            status=ProcessingStatus.PENDING,
        )

        try:
            # Parse file
            result.status = ProcessingStatus.PARSING
            logger.info(f"Parsing file: {file_path.name}")

            parse_result = self._registry.parse(file_path, **options)
            result.flow_name = parse_result.flow_name
            result.table_name = parse_result.table_name

            # Load to database
            result.status = ProcessingStatus.LOADING
            logger.info(f"Loading to table: {parse_result.table_name}")

            loader = self._get_loader()

            # Check for existing file
            if loader.file_exists(parse_result.table_name, file_path.name):
                result.status = ProcessingStatus.SKIPPED
                result.completed_at = datetime.now()
                logger.info(f"Skipped (already loaded): {file_path.name}")
                return result

            # Perform load
            load_result = loader.load(
                records=parse_result.iter_records(),
                table_name=parse_result.table_name,
                columns=parse_result.columns,
                filename=file_path.name,
                flow_pattern=parse_result.schema_name or "",
                checksum=metadata.checksum or metadata.compute_checksum(),
                column_types=parse_result.column_types,
                default_type=parse_result.default_type,
            )

            result.rows_loaded = load_result.rows_loaded
            result.mark_completed(load_result.rows_loaded)
            logger.info(
                f"Loaded {load_result.rows_loaded} rows from {file_path.name} "
                f"to {parse_result.table_name}"
            )

        except DuplicateFileError:
            result.status = ProcessingStatus.SKIPPED
            result.completed_at = datetime.now()
            logger.info(f"Skipped (duplicate): {file_path.name}")

        except ParserError as e:
            result.mark_failed(e)
            logger.error(f"Parse error for {file_path.name}: {e}")

        except TelecomETLError as e:
            result.mark_failed(e)
            logger.error(f"ETL error for {file_path.name}: {e}")

        except Exception as e:
            result.mark_failed(e)
            logger.exception(f"Unexpected error for {file_path.name}: {e}")

        return result

    def process_files(
        self,
        file_paths: list[Path],
        parallel: bool = True,
        max_workers: int | None = None,
        progress_callback: Callable[[ProcessingResult], None] | None = None,
    ) -> PipelineStats:
        """Process multiple files.

        Args:
            file_paths: List of files to process.
            parallel: Enable parallel processing.
            max_workers: Number of parallel workers.
            progress_callback: Called after each file completes.

        Returns:
            PipelineStats with aggregate statistics.
        """
        stats = PipelineStats()
        self._stats = stats

        if not file_paths:
            stats.finalize()
            return stats

        workers = max_workers or self._settings.processing.parallel_workers

        if parallel and workers > 1 and len(file_paths) > 1:
            # Parallel processing
            results = self._process_parallel(file_paths, workers)
        else:
            # Sequential processing
            results = self._process_sequential(file_paths)

        # Aggregate results
        for result in results:
            if result.status == ProcessingStatus.COMPLETED:
                stats.record_success(result.rows_loaded, table_name=result.table_name)
            elif result.status == ProcessingStatus.SKIPPED:
                stats.record_skip()
            else:
                stats.record_failure(
                    result.error_message or "Unknown error",
                    result.error_details,
                )

            if progress_callback:
                progress_callback(result)

        stats.finalize()
        self._stats = None

        logger.info(
            f"Pipeline complete: {stats.files_succeeded}/{stats.files_processed} succeeded, "
            f"{stats.total_rows_loaded} rows loaded in {stats.duration_seconds:.2f}s"
        )

        return stats

    def _process_sequential(
        self, file_paths: list[Path]
    ) -> Iterator[ProcessingResult]:
        """Process files sequentially."""
        for path in file_paths:
            yield self.process_file(path)

    def _process_parallel(
        self, file_paths: list[Path], max_workers: int
    ) -> Iterator[ProcessingResult]:
        """Process files in parallel using worker pool."""
        # Note: For database-heavy workloads, use threads (I/O bound)
        # For CPU-heavy parsing, use processes
        with WorkerPool(max_workers=max_workers, use_processes=False) as pool:
            for work_result in pool.map(self.process_file, file_paths):
                yield work_result.result

    def process_directory(
        self,
        directory: Path,
        pattern: str = "*",
        recursive: bool = False,
        **options,
    ) -> PipelineStats:
        """Process all matching files in a directory.

        Args:
            directory: Directory to scan.
            pattern: Glob pattern for file matching.
            recursive: Include subdirectories.
            **options: Additional processing options.

        Returns:
            PipelineStats with results.
        """
        if recursive:
            files = list(directory.rglob(pattern))
        else:
            files = list(directory.glob(pattern))

        # Filter to files only
        files = [f for f in files if f.is_file()]

        logger.info(f"Found {len(files)} files matching '{pattern}' in {directory}")

        return self.process_files(files, **options)

    @property
    def current_stats(self) -> Optional[PipelineStats]:
        """Get statistics for current processing run."""
        return self._stats

    def close(self) -> None:
        """Release resources."""
        if self._loader is not None:
            self._loader.close()
            self._loader = None
        if self._pool is not None:
            self._pool.close()
            self._pool = None

    def __enter__(self) -> "PipelineEngine":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()


def create_engine(
    db_host: str = "localhost",
    db_port: int = 5433,
    db_name: str = "conv",
    db_user: str = "postgres",
    db_password: str = "1234",
    db_schema: str = "tables",
    batch_size: int = 5000,
    parallel_workers: int = 4,
    durability: str = "standard",
) -> PipelineEngine:
    """Create a pipeline engine with custom settings.

    Convenience function for creating an engine without using
    environment variables.

    Args:
        db_host: Database host.
        db_port: Database port.
        db_name: Database name.
        db_user: Database user.
        db_password: Database password.
        db_schema: PostgreSQL schema.
        batch_size: Rows per batch.
        parallel_workers: Number of workers.
        durability: Durability level.

    Returns:
        Configured PipelineEngine.
    """
    from config.settings import (
        DatabaseSettings,
        ProcessingSettings,
        Settings,
    )

    db_settings = DatabaseSettings(
        host=db_host,
        port=db_port,
        name=db_name,
        user=db_user,
        password=db_password,
        schema_name=db_schema,
    )

    processing_settings = ProcessingSettings(
        batch_size=batch_size,
        parallel_workers=parallel_workers,
        durability=durability,
    )

    settings = Settings(
        db=db_settings,
        processing=processing_settings,
    )

    pool = DatabasePool(db_settings)

    return PipelineEngine(
        settings=settings,
        db_pool=pool,
    )
