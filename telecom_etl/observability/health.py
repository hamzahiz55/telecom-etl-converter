"""Health check utilities for monitoring system status."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Callable, Optional

from telecom_etl.database.pool import DatabasePool


class HealthStatus(str, Enum):
    """Health check status."""

    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNHEALTHY = "unhealthy"


@dataclass
class HealthCheckResult:
    """Result of a single health check."""

    name: str
    status: HealthStatus
    message: str = ""
    duration_ms: float = 0
    details: dict[str, Any] = field(default_factory=dict)
    timestamp: datetime = field(default_factory=datetime.now)


@dataclass
class OverallHealth:
    """Overall health status."""

    status: HealthStatus
    checks: list[HealthCheckResult]
    timestamp: datetime = field(default_factory=datetime.now)

    @property
    def is_healthy(self) -> bool:
        return self.status == HealthStatus.HEALTHY


class HealthChecker:
    """System health checker.

    Runs various health checks and aggregates results.

    Example:
        checker = HealthChecker()
        checker.register_check("database", check_database)
        health = checker.check_all()
        if not health.is_healthy:
            print("System unhealthy!")
    """

    def __init__(self):
        self._checks: dict[str, Callable[[], HealthCheckResult]] = {}

    def register_check(
        self,
        name: str,
        check_fn: Callable[[], HealthCheckResult],
    ) -> None:
        """Register a health check.

        Args:
            name: Check name.
            check_fn: Function that performs the check.
        """
        self._checks[name] = check_fn

    def check(self, name: str) -> HealthCheckResult:
        """Run a single health check.

        Args:
            name: Check name.

        Returns:
            Health check result.
        """
        if name not in self._checks:
            return HealthCheckResult(
                name=name,
                status=HealthStatus.UNHEALTHY,
                message=f"Unknown check: {name}",
            )

        start = time.perf_counter()
        try:
            result = self._checks[name]()
            result.duration_ms = (time.perf_counter() - start) * 1000
            return result
        except Exception as e:
            return HealthCheckResult(
                name=name,
                status=HealthStatus.UNHEALTHY,
                message=str(e),
                duration_ms=(time.perf_counter() - start) * 1000,
            )

    def check_all(self) -> OverallHealth:
        """Run all health checks.

        Returns:
            Overall health status.
        """
        results = [self.check(name) for name in self._checks]

        # Determine overall status
        if all(r.status == HealthStatus.HEALTHY for r in results):
            status = HealthStatus.HEALTHY
        elif any(r.status == HealthStatus.UNHEALTHY for r in results):
            status = HealthStatus.UNHEALTHY
        else:
            status = HealthStatus.DEGRADED

        return OverallHealth(status=status, checks=results)

    def to_dict(self) -> dict[str, Any]:
        """Get health status as dictionary."""
        health = self.check_all()
        return {
            "status": health.status.value,
            "timestamp": health.timestamp.isoformat(),
            "checks": [
                {
                    "name": check.name,
                    "status": check.status.value,
                    "message": check.message,
                    "duration_ms": round(check.duration_ms, 2),
                    "details": check.details,
                }
                for check in health.checks
            ],
        }


def create_database_check(pool: DatabasePool) -> Callable[[], HealthCheckResult]:
    """Create a database health check function.

    Args:
        pool: Database pool to check.

    Returns:
        Health check function.
    """

    def check() -> HealthCheckResult:
        try:
            is_healthy = pool.health_check()
            stats = pool.stats

            if is_healthy:
                return HealthCheckResult(
                    name="database",
                    status=HealthStatus.HEALTHY,
                    message="Database connection OK",
                    details=stats,
                )
            else:
                return HealthCheckResult(
                    name="database",
                    status=HealthStatus.UNHEALTHY,
                    message="Database health check failed",
                    details=stats,
                )
        except Exception as e:
            return HealthCheckResult(
                name="database",
                status=HealthStatus.UNHEALTHY,
                message=f"Database error: {e}",
            )

    return check


def create_disk_check(
    path: str,
    min_free_gb: float = 1.0,
) -> Callable[[], HealthCheckResult]:
    """Create a disk space health check function.

    Args:
        path: Path to check.
        min_free_gb: Minimum free space in GB.

    Returns:
        Health check function.
    """
    import shutil

    def check() -> HealthCheckResult:
        try:
            usage = shutil.disk_usage(path)
            free_gb = usage.free / (1024**3)
            total_gb = usage.total / (1024**3)
            used_percent = (usage.used / usage.total) * 100

            details = {
                "path": path,
                "free_gb": round(free_gb, 2),
                "total_gb": round(total_gb, 2),
                "used_percent": round(used_percent, 1),
            }

            if free_gb < min_free_gb:
                return HealthCheckResult(
                    name="disk",
                    status=HealthStatus.UNHEALTHY,
                    message=f"Low disk space: {free_gb:.1f}GB free",
                    details=details,
                )
            elif free_gb < min_free_gb * 2:
                return HealthCheckResult(
                    name="disk",
                    status=HealthStatus.DEGRADED,
                    message=f"Disk space warning: {free_gb:.1f}GB free",
                    details=details,
                )
            else:
                return HealthCheckResult(
                    name="disk",
                    status=HealthStatus.HEALTHY,
                    message=f"Disk space OK: {free_gb:.1f}GB free",
                    details=details,
                )
        except Exception as e:
            return HealthCheckResult(
                name="disk",
                status=HealthStatus.UNHEALTHY,
                message=f"Disk check error: {e}",
            )

    return check
