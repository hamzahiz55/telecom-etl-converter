"""Prometheus-compatible metrics for monitoring.

Tracks:
- Files processed (by flow, status)
- Rows loaded (by table)
- Processing duration
- Error counts
- Queue depths
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from threading import Lock
from typing import Any, Optional


@dataclass
class MetricValue:
    """A single metric value with labels."""

    name: str
    value: float
    labels: dict[str, str] = field(default_factory=dict)
    timestamp: datetime = field(default_factory=datetime.now)


class Counter:
    """A counter metric that only increases."""

    def __init__(self, name: str, description: str, labels: list[str] | None = None):
        self.name = name
        self.description = description
        self.label_names = labels or []
        self._values: dict[tuple, float] = {}
        self._lock = Lock()

    def inc(self, amount: float = 1, **labels) -> None:
        """Increment the counter.

        Args:
            amount: Amount to increment by.
            **labels: Label values.
        """
        key = tuple(labels.get(l, "") for l in self.label_names)
        with self._lock:
            self._values[key] = self._values.get(key, 0) + amount

    def get(self, **labels) -> float:
        """Get current counter value."""
        key = tuple(labels.get(l, "") for l in self.label_names)
        return self._values.get(key, 0)

    def values(self) -> list[MetricValue]:
        """Get all metric values."""
        result = []
        with self._lock:
            for key, value in self._values.items():
                labels = dict(zip(self.label_names, key))
                result.append(MetricValue(self.name, value, labels))
        return result


class Gauge:
    """A gauge metric that can go up and down."""

    def __init__(self, name: str, description: str, labels: list[str] | None = None):
        self.name = name
        self.description = description
        self.label_names = labels or []
        self._values: dict[tuple, float] = {}
        self._lock = Lock()

    def set(self, value: float, **labels) -> None:
        """Set the gauge value."""
        key = tuple(labels.get(l, "") for l in self.label_names)
        with self._lock:
            self._values[key] = value

    def inc(self, amount: float = 1, **labels) -> None:
        """Increment the gauge."""
        key = tuple(labels.get(l, "") for l in self.label_names)
        with self._lock:
            self._values[key] = self._values.get(key, 0) + amount

    def dec(self, amount: float = 1, **labels) -> None:
        """Decrement the gauge."""
        self.inc(-amount, **labels)

    def get(self, **labels) -> float:
        """Get current gauge value."""
        key = tuple(labels.get(l, "") for l in self.label_names)
        return self._values.get(key, 0)

    def values(self) -> list[MetricValue]:
        """Get all metric values."""
        result = []
        with self._lock:
            for key, value in self._values.items():
                labels = dict(zip(self.label_names, key))
                result.append(MetricValue(self.name, value, labels))
        return result


class Histogram:
    """A histogram metric for measuring distributions."""

    DEFAULT_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, float("inf"))

    def __init__(
        self,
        name: str,
        description: str,
        labels: list[str] | None = None,
        buckets: tuple[float, ...] | None = None,
    ):
        self.name = name
        self.description = description
        self.label_names = labels or []
        self.buckets = buckets or self.DEFAULT_BUCKETS
        self._counts: dict[tuple, dict[float, int]] = {}
        self._sums: dict[tuple, float] = {}
        self._totals: dict[tuple, int] = {}
        self._lock = Lock()

    def observe(self, value: float, **labels) -> None:
        """Record an observation."""
        key = tuple(labels.get(l, "") for l in self.label_names)
        with self._lock:
            if key not in self._counts:
                self._counts[key] = {b: 0 for b in self.buckets}
                self._sums[key] = 0
                self._totals[key] = 0

            for bucket in self.buckets:
                if value <= bucket:
                    self._counts[key][bucket] += 1

            self._sums[key] += value
            self._totals[key] += 1

    @contextmanager
    def time(self, **labels):
        """Context manager to time a block of code."""
        start = time.perf_counter()
        try:
            yield
        finally:
            self.observe(time.perf_counter() - start, **labels)

    def values(self) -> list[MetricValue]:
        """Get all metric values."""
        result = []
        with self._lock:
            for key, counts in self._counts.items():
                labels = dict(zip(self.label_names, key))
                # Add bucket values
                for bucket, count in counts.items():
                    bucket_labels = {**labels, "le": str(bucket)}
                    result.append(MetricValue(f"{self.name}_bucket", count, bucket_labels))
                # Add sum and count
                result.append(MetricValue(f"{self.name}_sum", self._sums[key], labels))
                result.append(MetricValue(f"{self.name}_count", self._totals[key], labels))
        return result


class MetricsCollector:
    """Collector for all application metrics."""

    def __init__(self):
        # File processing metrics
        self.files_processed = Counter(
            "telecom_etl_files_processed_total",
            "Total files processed",
            ["flow", "status"],
        )

        self.rows_loaded = Counter(
            "telecom_etl_rows_loaded_total",
            "Total rows loaded",
            ["table"],
        )

        self.processing_errors = Counter(
            "telecom_etl_errors_total",
            "Total processing errors",
            ["flow", "error_type"],
        )

        # Duration metrics
        self.processing_duration = Histogram(
            "telecom_etl_processing_seconds",
            "File processing duration",
            ["flow"],
            buckets=(0.1, 0.5, 1, 2, 5, 10, 30, 60, 120, 300),
        )

        self.load_duration = Histogram(
            "telecom_etl_load_seconds",
            "Database load duration",
            ["table"],
        )

        # Current state metrics
        self.queue_depth = Gauge(
            "telecom_etl_queue_depth",
            "Current processing queue depth",
        )

        self.active_workers = Gauge(
            "telecom_etl_active_workers",
            "Currently active workers",
        )

        self.db_connections = Gauge(
            "telecom_etl_db_connections",
            "Active database connections",
        )

    def record_file_processed(
        self,
        flow: str,
        status: str,
        rows: int,
        duration: float,
        table: str | None = None,
    ) -> None:
        """Record a processed file.

        Args:
            flow: Flow/schema name.
            status: Processing status (completed, failed, skipped).
            rows: Number of rows loaded.
            duration: Processing duration in seconds.
            table: Target table name.
        """
        self.files_processed.inc(flow=flow, status=status)
        self.processing_duration.observe(duration, flow=flow)

        if rows > 0 and table:
            self.rows_loaded.inc(rows, table=table)

    def record_error(self, flow: str, error_type: str) -> None:
        """Record a processing error."""
        self.processing_errors.inc(flow=flow, error_type=error_type)

    def export_prometheus(self) -> str:
        """Export metrics in Prometheus format.

        Returns:
            Prometheus-formatted metrics string.
        """
        lines = []

        for metric in [
            self.files_processed,
            self.rows_loaded,
            self.processing_errors,
            self.processing_duration,
            self.load_duration,
            self.queue_depth,
            self.active_workers,
            self.db_connections,
        ]:
            lines.append(f"# HELP {metric.name} {metric.description}")
            lines.append(f"# TYPE {metric.name} {type(metric).__name__.lower()}")

            for value in metric.values():
                if value.labels:
                    label_str = ",".join(
                        f'{k}="{v}"' for k, v in value.labels.items()
                    )
                    lines.append(f"{value.name}{{{label_str}}} {value.value}")
                else:
                    lines.append(f"{value.name} {value.value}")

            lines.append("")

        return "\n".join(lines)

    def get_summary(self) -> dict[str, Any]:
        """Get a summary of all metrics.

        Returns:
            Dictionary with metric summaries.
        """
        return {
            "files_processed": sum(v.value for v in self.files_processed.values()),
            "rows_loaded": sum(v.value for v in self.rows_loaded.values()),
            "errors": sum(v.value for v in self.processing_errors.values()),
            "queue_depth": self.queue_depth.get(),
            "active_workers": self.active_workers.get(),
        }


# Global metrics instance
_metrics: Optional[MetricsCollector] = None


def get_metrics() -> MetricsCollector:
    """Get the global metrics collector."""
    global _metrics
    if _metrics is None:
        _metrics = MetricsCollector()
    return _metrics
