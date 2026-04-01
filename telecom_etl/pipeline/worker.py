"""Worker pool for parallel file processing.

Provides both thread-based and process-based parallelism depending
on the workload characteristics.
"""

from __future__ import annotations

import os
from concurrent.futures import (
    Future,
    ProcessPoolExecutor,
    ThreadPoolExecutor,
    as_completed,
)
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from telecom_etl.models import ProcessingResult, ProcessingStatus


@dataclass
class WorkItem:
    """A single work item for processing."""

    file_path: Path
    options: dict[str, Any]
    priority: int = 0


@dataclass
class WorkResult:
    """Result of processing a work item."""

    work_item: WorkItem
    result: ProcessingResult
    exception: Optional[Exception] = None


class WorkerPool:
    """Pool of workers for parallel file processing.

    Supports both thread-based and process-based execution:
    - Threads: Better for I/O-bound work (network, disk)
    - Processes: Better for CPU-bound work (parsing, transformation)

    Example:
        pool = WorkerPool(max_workers=4, use_processes=True)
        results = pool.map(process_file, [path1, path2, path3])
    """

    def __init__(
        self,
        max_workers: int | None = None,
        use_processes: bool = False,
    ):
        """Initialize worker pool.

        Args:
            max_workers: Maximum concurrent workers (default: CPU count).
            use_processes: Use processes instead of threads.
        """
        self._max_workers = max_workers or min(32, (os.cpu_count() or 1) + 4)
        self._use_processes = use_processes
        self._executor: Optional[ThreadPoolExecutor | ProcessPoolExecutor] = None

    def _get_executor(self) -> ThreadPoolExecutor | ProcessPoolExecutor:
        """Get or create the executor."""
        if self._executor is None:
            if self._use_processes:
                self._executor = ProcessPoolExecutor(max_workers=self._max_workers)
            else:
                self._executor = ThreadPoolExecutor(max_workers=self._max_workers)
        return self._executor

    def submit(
        self,
        fn: Callable[..., Any],
        *args,
        **kwargs,
    ) -> Future:
        """Submit a single task.

        Args:
            fn: Function to execute.
            *args: Positional arguments.
            **kwargs: Keyword arguments.

        Returns:
            Future representing the pending result.
        """
        return self._get_executor().submit(fn, *args, **kwargs)

    def map(
        self,
        fn: Callable[[Path], ProcessingResult],
        file_paths: list[Path],
        timeout: float | None = None,
    ) -> Iterator[WorkResult]:
        """Process multiple files in parallel.

        Args:
            fn: Processing function that takes a file path.
            file_paths: List of files to process.
            timeout: Maximum time per file.

        Yields:
            WorkResult for each processed file.
        """
        executor = self._get_executor()
        futures: dict[Future, WorkItem] = {}

        # Submit all work items
        for path in file_paths:
            work_item = WorkItem(file_path=path, options={})
            future = executor.submit(fn, path)
            futures[future] = work_item

        # Collect results as they complete
        for future in as_completed(futures, timeout=timeout):
            work_item = futures[future]
            try:
                result = future.result()
                yield WorkResult(work_item=work_item, result=result)
            except Exception as e:
                # Create failed result
                from telecom_etl.models import FileMetadata
                metadata = FileMetadata.from_path(work_item.file_path)
                failed_result = ProcessingResult(
                    file_metadata=metadata,
                    status=ProcessingStatus.FAILED,
                    error_message=str(e),
                )
                yield WorkResult(
                    work_item=work_item,
                    result=failed_result,
                    exception=e,
                )

    def map_unordered(
        self,
        fn: Callable[[WorkItem], ProcessingResult],
        work_items: list[WorkItem],
    ) -> Iterator[WorkResult]:
        """Process work items in parallel, yielding as completed.

        Results are yielded in completion order, not submission order.

        Args:
            fn: Processing function.
            work_items: List of work items.

        Yields:
            WorkResult for each completed item.
        """
        executor = self._get_executor()
        futures: dict[Future, WorkItem] = {}

        for item in work_items:
            future = executor.submit(fn, item)
            futures[future] = item

        for future in as_completed(futures):
            work_item = futures[future]
            try:
                result = future.result()
                yield WorkResult(work_item=work_item, result=result)
            except Exception as e:
                from telecom_etl.models import FileMetadata
                metadata = FileMetadata.from_path(work_item.file_path)
                failed_result = ProcessingResult(
                    file_metadata=metadata,
                    status=ProcessingStatus.FAILED,
                    error_message=str(e),
                )
                yield WorkResult(
                    work_item=work_item,
                    result=failed_result,
                    exception=e,
                )

    def shutdown(self, wait: bool = True) -> None:
        """Shutdown the worker pool.

        Args:
            wait: Wait for pending tasks to complete.
        """
        if self._executor is not None:
            self._executor.shutdown(wait=wait)
            self._executor = None

    def __enter__(self) -> "WorkerPool":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.shutdown(wait=True)

    @property
    def max_workers(self) -> int:
        return self._max_workers
