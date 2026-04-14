"""Modern CLI for Telecom ETL pipeline.

Provides commands for:
- Converting files (CSV, ASN.1)
- Collecting from remote sources
- Checking system status
- Managing database schemas
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Optional

import click
from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn, BarColumn, TaskProgressColumn
from rich.table import Table


console = Console()


class Context:
    """CLI context object passed to commands."""

    def __init__(self):
        self.settings = None
        self.verbose = False
        self.debug = False


pass_context = click.make_pass_decorator(Context, ensure=True)


@click.group()
@click.option("-v", "--verbose", is_flag=True, help="Enable verbose output")
@click.option("--debug", is_flag=True, help="Enable debug mode")
@click.option(
    "--config",
    type=click.Path(exists=True, path_type=Path),
    help="Path to .env config file",
)
@click.version_option(version="1.0.0", prog_name="telecom-etl")
@pass_context
def cli(ctx: Context, verbose: bool, debug: bool, config: Optional[Path]):
    """Telecom ETL - High-performance data pipeline for telecom billing data.

    Process ASN.1 encoded files, CSV/delimited files, and load them into PostgreSQL.
    """
    ctx.verbose = verbose
    ctx.debug = debug

    # Configure logging
    from telecom_etl.observability.logging import configure_logging

    log_level = "DEBUG" if debug else ("INFO" if verbose else "WARNING")
    log_format = "console" if sys.stderr.isatty() else "json"
    configure_logging(level=log_level, format_type=log_format)

    # Load settings
    if config:
        from config.settings import load_settings_from_file
        ctx.settings = load_settings_from_file(config)
    else:
        from config.settings import get_settings
        ctx.settings = get_settings()


@cli.command()
@click.argument("files", nargs=-1, type=click.Path(exists=True, path_type=Path))
@click.option(
    "-d", "--directory",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    help="Process all files in directory",
)
@click.option("-p", "--pattern", default="*", help="File pattern for directory mode")
@click.option("-r", "--recursive", is_flag=True, help="Recurse into subdirectories")
@click.option(
    "-w", "--workers",
    type=int,
    default=None,
    help="Number of parallel workers",
)
@click.option("--sequential", is_flag=True, help="Disable parallel processing")
@click.option(
    "--batch-size",
    type=int,
    default=None,
    help="Rows per database batch",
)
@click.option(
    "--durability",
    type=click.Choice(["low", "standard", "high"]),
    default=None,
    help="Database durability level",
)
@click.option("--dry-run", is_flag=True, help="Parse files without loading to database")
@pass_context
def convert(
    ctx: Context,
    files: tuple[Path, ...],
    directory: Optional[Path],
    pattern: str,
    recursive: bool,
    workers: Optional[int],
    sequential: bool,
    batch_size: Optional[int],
    durability: Optional[str],
    dry_run: bool,
):
    """Convert and load files to PostgreSQL.

    \b
    Examples:
        telecom-etl convert data.csv
        telecom-etl convert *.csv --workers 8
        telecom-etl convert -d /data/incoming -p "*.txt" --recursive
    """
    # Gather files
    file_list = list(files)

    if directory:
        if recursive:
            file_list.extend(directory.rglob(pattern))
        else:
            file_list.extend(directory.glob(pattern))
        file_list = [f for f in file_list if f.is_file()]

    if not file_list:
        console.print("[yellow]No files to process[/yellow]")
        return

    console.print(f"[bold]Processing {len(file_list)} file(s)[/bold]")

    if dry_run:
        console.print("[yellow]Dry run mode - files will be parsed but not loaded[/yellow]")
        _dry_run_files(file_list)
        return

    # Create pipeline engine
    from telecom_etl.pipeline.engine import PipelineEngine

    settings = ctx.settings
    if batch_size:
        settings.processing.batch_size = batch_size
    if durability:
        settings.processing.durability = durability
    if workers:
        settings.processing.parallel_workers = workers

    with PipelineEngine(settings=settings) as engine:
        # Pre-establish DB connection to avoid cold-start latency
        if not dry_run:
            engine.warmup()

        # Process with progress bar
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
            console=console,
        ) as progress:
            task = progress.add_task("Processing files...", total=len(file_list))

            def on_progress(result):
                progress.advance(task)
                status_color = "green" if result.status.value == "completed" else "red"
                if ctx.verbose:
                    console.print(
                        f"  [{status_color}]{result.status.value}[/{status_color}] "
                        f"{result.file_metadata.filename} ({result.rows_loaded} rows)"
                    )

            stats = engine.process_files(
                file_list,
                parallel=not sequential,
                max_workers=workers,
                progress_callback=on_progress,
            )

    # Print summary
    _print_stats(stats)


def _dry_run_files(files: list[Path]):
    """Parse files without loading."""
    from telecom_etl.parsers.registry import get_default_registry

    registry = get_default_registry()
    table = Table(title="Dry Run Results")
    table.add_column("File", style="cyan")
    table.add_column("Flow", style="green")
    table.add_column("Table", style="blue")
    table.add_column("Columns", justify="right")
    table.add_column("Status", style="yellow")

    for file_path in files:
        try:
            parser = registry.get_parser(file_path)
            if parser:
                result = parser.parse(file_path)
                table.add_row(
                    file_path.name,
                    result.flow_name,
                    result.table_name,
                    str(len(result.columns)),
                    "OK",
                )
            else:
                table.add_row(file_path.name, "-", "-", "-", "No parser")
        except Exception as e:
            table.add_row(file_path.name, "-", "-", "-", f"Error: {e}")

    console.print(table)


def _print_stats(stats):
    """Print processing statistics."""
    table = Table(title="Processing Summary")
    table.add_column("Metric", style="cyan")
    table.add_column("Value", justify="right", style="green")

    table.add_row("Files Processed", str(stats.files_processed))
    table.add_row("Files Succeeded", str(stats.files_succeeded))
    table.add_row("Files Failed", str(stats.files_failed))
    table.add_row("Files Skipped", str(stats.files_skipped))
    table.add_row("Total Rows Loaded", f"{stats.total_rows_loaded:,}")

    if stats.duration_seconds:
        table.add_row("Duration", f"{stats.duration_seconds:.2f}s")
        if stats.total_rows_loaded > 0:
            rps = stats.total_rows_loaded / stats.duration_seconds
            table.add_row("Rows/Second", f"{rps:,.0f}")

    if stats.tables_loaded:
        table.add_row("Tables", ", ".join(stats.tables_loaded))
    table.add_row("Success Rate", f"{stats.success_rate:.1%}")

    console.print(table)

    if stats.errors:
        console.print("\n[red bold]Errors:[/red bold]")
        for error in stats.errors[:5]:  # Show first 5 errors
            console.print(f"  • {error['error']}")
        if len(stats.errors) > 5:
            console.print(f"  ... and {len(stats.errors) - 5} more")


@cli.command()
@click.option(
    "-c", "--config",
    type=click.Path(exists=True, path_type=Path),
    default="collect.json",
    help="Collector configuration file",
)
@click.option("--once", is_flag=True, help="Run single collection cycle")
@click.option(
    "-i", "--interval",
    type=int,
    help="Polling interval in seconds",
)
@click.option("--source", help="Only collect from specific source")
@pass_context
def collect(
    ctx: Context,
    config: Path,
    once: bool,
    interval: Optional[int],
    source: Optional[str],
):
    """Collect files from remote sources.

    \b
    Examples:
        telecom-etl collect --once
        telecom-etl collect --interval 60
        telecom-etl collect --source my_server
    """
    import json
    import time

    from telecom_etl.collectors.ssh import SSHCollector
    from telecom_etl.models import SourceConfig
    from telecom_etl.pipeline.engine import PipelineEngine
    from telecom_etl.state.store import StateStore

    # Load collector config
    try:
        collector_config = json.loads(config.read_text())
    except Exception as e:
        console.print(f"[red]Failed to load config: {e}[/red]")
        raise SystemExit(1)

    # Parse sources
    sources = []
    for entry in collector_config.get("sources", []):
        src = SourceConfig(**entry)
        if source and src.name != source:
            continue
        sources.append(src)

    if not sources:
        console.print("[yellow]No sources to collect from[/yellow]")
        return

    staging_dir = Path(collector_config.get("staging_dir", "staging"))
    poll_interval = interval or collector_config.get("poll_interval", 300)

    console.print(f"[bold]Collecting from {len(sources)} source(s)[/bold]")

    collector = SSHCollector()
    state_store = StateStore(ctx.settings.collector.state_file)
    engine = PipelineEngine(settings=ctx.settings)

    def run_cycle():
        """Run a single collection cycle."""
        total_files = 0
        skip_set = state_store.get_converted_keys()

        for src in sources:
            console.print(f"\n[cyan]Collecting from {src.name}...[/cyan]")

            try:
                for collected in collector.collect(src, staging_dir, skip_set):
                    console.print(f"  Downloaded: {collected.filename}")
                    state_store.mark_downloaded(
                        src.name,
                        collected.remote_path,
                        collected.checksum,
                    )

                    # Process the file
                    result = engine.process_file(collected.local_path)

                    if result.status.value == "completed":
                        state_store.mark_converted(
                            src.name,
                            collected.remote_path,
                            collected.checksum,
                        )
                        console.print(
                            f"  [green]Loaded {result.rows_loaded} rows to "
                            f"{result.table_name}[/green]"
                        )
                        # Clean up local file
                        collected.local_path.unlink(missing_ok=True)
                    else:
                        console.print(
                            f"  [red]Failed: {result.error_message}[/red]"
                        )

                    total_files += 1

            except Exception as e:
                console.print(f"  [red]Error: {e}[/red]")

        return total_files

    try:
        if once:
            count = run_cycle()
            console.print(f"\n[bold]Collected {count} file(s)[/bold]")
        else:
            console.print(f"[dim]Polling every {poll_interval}s (Ctrl+C to stop)[/dim]")
            while True:
                run_cycle()
                time.sleep(poll_interval)

    except KeyboardInterrupt:
        console.print("\n[yellow]Stopped by user[/yellow]")

    finally:
        engine.close()


@cli.command()
@pass_context
def status(ctx: Context):
    """Show system status and health checks."""
    from telecom_etl.database.pool import get_pool
    from telecom_etl.observability.health import (
        HealthChecker,
        create_database_check,
        create_disk_check,
    )
    from telecom_etl.observability.metrics import get_metrics

    console.print("[bold]System Status[/bold]\n")

    # Health checks
    checker = HealthChecker()

    try:
        pool = get_pool(ctx.settings.db)
        checker.register_check("database", create_database_check(pool))
    except Exception as e:
        console.print(f"[red]Database unavailable: {e}[/red]")

    checker.register_check("disk", create_disk_check("."))

    health = checker.check_all()

    table = Table(title="Health Checks")
    table.add_column("Check", style="cyan")
    table.add_column("Status")
    table.add_column("Message")
    table.add_column("Duration", justify="right")

    for check in health.checks:
        status_style = {
            "healthy": "green",
            "degraded": "yellow",
            "unhealthy": "red",
        }.get(check.status.value, "white")

        table.add_row(
            check.name,
            f"[{status_style}]{check.status.value}[/{status_style}]",
            check.message,
            f"{check.duration_ms:.1f}ms",
        )

    console.print(table)

    # Metrics summary
    metrics = get_metrics()
    summary = metrics.get_summary()

    console.print("\n[bold]Metrics Summary[/bold]")
    for key, value in summary.items():
        console.print(f"  {key}: {value}")


@cli.command()
@click.option("--table", "-t", help="Show info for specific table")
@click.option("--list", "list_tables", is_flag=True, help="List all tables")
@pass_context
def db(ctx: Context, table: Optional[str], list_tables: bool):
    """Database information and management."""
    from telecom_etl.database.pool import get_pool
    from telecom_etl.database.schema import SchemaManager

    pool = get_pool(ctx.settings.db)
    schema_mgr = SchemaManager(pool, ctx.settings.db.schema_name)

    if list_tables:
        tables = schema_mgr.list_tables()
        console.print(f"[bold]Tables in schema '{ctx.settings.db.schema_name}':[/bold]")
        for t in tables:
            row_count = schema_mgr.get_row_count(t)
            console.print(f"  • {t} ({row_count:,} rows)")
        return

    if table:
        stats = schema_mgr.get_table_stats(table)
        if not stats.get("exists"):
            console.print(f"[red]Table '{table}' not found[/red]")
            return

        console.print(f"[bold]Table: {table}[/bold]")
        console.print(f"  Rows: {stats['row_count']:,}")
        console.print(f"  Size: {stats['size']}")
        console.print(f"  Columns ({stats['column_count']}):")
        for col in stats["columns"][:20]:
            console.print(f"    • {col}")
        if len(stats["columns"]) > 20:
            console.print(f"    ... and {len(stats['columns']) - 20} more")
        return

    # Show database connection info
    console.print("[bold]Database Configuration[/bold]")
    console.print(f"  Host: {ctx.settings.db.host}:{ctx.settings.db.port}")
    console.print(f"  Database: {ctx.settings.db.name}")
    console.print(f"  Schema: {ctx.settings.db.schema_name}")
    console.print(f"  Pool Size: {ctx.settings.db.pool_size}")

    if pool.health_check():
        console.print("  Status: [green]Connected[/green]")
    else:
        console.print("  Status: [red]Disconnected[/red]")


@cli.command()
@click.argument("file", type=click.Path(exists=True, path_type=Path))
@click.option("--lines", "-n", default=10, help="Number of lines to show")
@pass_context
def inspect(ctx: Context, file: Path, lines: int):
    """Inspect a file and show parsing details."""
    from telecom_etl.parsers.registry import get_default_registry

    registry = get_default_registry()

    console.print(f"[bold]File: {file.name}[/bold]")
    console.print(f"  Size: {file.stat().st_size:,} bytes")

    parser = registry.get_parser(file)
    if not parser:
        console.print("[red]No parser found for this file[/red]")
        return

    console.print(f"  Parser: {parser.name}")

    try:
        result = parser.parse(file)
        console.print(f"  Flow: {result.flow_name}")
        console.print(f"  Table: {result.table_name}")
        console.print(f"  Schema: {result.schema_name or 'auto-detected'}")
        console.print(f"  Delimiter: {result.delimiter or 'N/A'}")
        console.print(f"  Encoding: {result.encoding}")
        console.print(f"\n[bold]Columns ({len(result.columns)}):[/bold]")

        for col in result.columns[:10]:
            console.print(f"    • {col}")
        if len(result.columns) > 10:
            console.print(f"    ... and {len(result.columns) - 10} more")

        console.print(f"\n[bold]Sample Records ({lines}):[/bold]")
        table = Table()
        for col in result.columns[:5]:
            table.add_column(col, overflow="ellipsis", max_width=30)
        if len(result.columns) > 5:
            table.add_column("...", style="dim")

        for i, record in enumerate(result.iter_records()):
            if i >= lines:
                break
            row = [str(record.get(col, ""))[:30] for col in result.columns[:5]]
            if len(result.columns) > 5:
                row.append("...")
            table.add_row(*row)

        console.print(table)

    except Exception as e:
        console.print(f"[red]Parse error: {e}[/red]")


@cli.command()
@click.argument("files", nargs=-1, type=click.Path(exists=True, path_type=Path))
@click.option("-d", "--directory", type=click.Path(exists=True, path_type=Path), help="Profile all files in directory")
@click.option("-p", "--pattern", default="*", help="File pattern for directory mode")
@click.option("--margin", default=1.2, help="Safety margin multiplier for max length (default: 1.2)")
@click.option("--min-length", default=10, help="Minimum VARCHAR length (default: 10)")
@click.option("--catalog", default="ascii_schemas.json", help="Schema catalog file to update")
@pass_context
def profile(ctx: Context, files: tuple[Path], directory: Optional[Path],
            pattern: str, margin: float, min_length: int, catalog: str):
    """Profile files to detect optimal column lengths.

    Scans data files to compute max value lengths per column, then updates
    the schema catalog with VARCHAR(n) types for database optimization.
    """
    import csv
    import io
    import json
    import math

    from telecom_etl.parsers.registry import get_default_registry

    # Collect files
    file_list = list(files)
    if directory:
        file_list.extend(sorted(directory.glob(pattern)))
    file_list = [f for f in file_list if f.is_file()]

    if not file_list:
        console.print("[red]No files specified.[/red]")
        return

    registry = get_default_registry()

    # Track max lengths per schema
    # schema_name -> {column_name -> max_length}
    schema_profiles: dict[str, dict[str, int]] = {}
    schema_meta: dict[str, dict] = {}  # schema_name -> {table, delimiter, patterns, headers}

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        console=console,
    ) as progress:
        task = progress.add_task("Profiling files...", total=len(file_list))

        for file_path in file_list:
            try:
                parser = registry.get_parser(file_path)
                if not parser or "csv" not in parser.name.lower():
                    progress.advance(task)
                    continue

                result = parser.parse(file_path)
                schema_name = result.schema_name or result.flow_name

                if schema_name not in schema_profiles:
                    schema_profiles[schema_name] = {}
                    schema_meta[schema_name] = {
                        "table": result.table_name,
                        "columns": result.columns,
                    }

                col_maxes = schema_profiles[schema_name]

                for record in result.iter_records():
                    for col, val in record.items():
                        if col.startswith("__"):
                            continue
                        val_len = len(str(val)) if val else 0
                        if val_len > col_maxes.get(col, 0):
                            col_maxes[col] = val_len

            except Exception as e:
                console.print(f"  [yellow]Warning: {file_path.name}: {e}[/yellow]")

            progress.advance(task)

    if not schema_profiles:
        console.print("[yellow]No CSV schemas profiled.[/yellow]")
        return

    # Load existing catalog
    catalog_path = Path(catalog)
    if catalog_path.exists():
        catalog_data = json.loads(catalog_path.read_text(encoding="utf-8"))
    else:
        catalog_data = {"schemas": []}

    existing_schemas = {s["name"]: s for s in catalog_data.get("schemas", [])}

    # Update schemas with column_types
    updated = 0
    for schema_name, col_maxes in schema_profiles.items():
        column_types = {}
        for col, max_len in sorted(col_maxes.items()):
            # Apply margin and minimum
            optimal = max(min_length, math.ceil(max_len * margin))
            # Round up to nice numbers
            if optimal <= 10:
                optimal = 10
            elif optimal <= 20:
                optimal = 20
            elif optimal <= 30:
                optimal = 30
            elif optimal <= 50:
                optimal = 50
            elif optimal <= 100:
                optimal = 100
            elif optimal <= 150:
                optimal = 150
            elif optimal <= 200:
                optimal = 200
            elif optimal <= 255:
                optimal = 255
            elif optimal <= 500:
                optimal = 500
            elif optimal <= 1000:
                optimal = 1000
            else:
                optimal = ((optimal // 500) + 1) * 500

            column_types[col] = f"VARCHAR({optimal})"

        default_type = "VARCHAR(255)"

        if schema_name in existing_schemas:
            existing_schemas[schema_name]["column_types"] = column_types
            existing_schemas[schema_name]["default_type"] = default_type
            updated += 1
        else:
            meta = schema_meta.get(schema_name, {})
            new_entry = {
                "name": schema_name,
                "patterns": [f"{schema_name}*"],
                "headers": meta.get("columns", []),
                "delimiter": "|",
                "table": meta.get("table", schema_name.lower()),
                "column_types": column_types,
                "default_type": default_type,
            }
            catalog_data["schemas"].append(new_entry)
            updated += 1

    # Rebuild schemas list preserving order
    catalog_data["schemas"] = [
        existing_schemas.get(s["name"], s) for s in catalog_data["schemas"]
    ]

    # Save
    catalog_path.write_text(
        json.dumps(catalog_data, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    # Display summary
    console.print(f"\n[bold]Profile Summary[/bold]")
    console.print(f"  Files scanned: {len(file_list)}")
    console.print(f"  Schemas updated: {updated}")
    console.print(f"  Catalog: {catalog_path}")

    for schema_name, col_maxes in schema_profiles.items():
        console.print(f"\n[bold]{schema_name}[/bold] ({len(col_maxes)} columns)")

        table = Table()
        table.add_column("Column", style="cyan", max_width=35)
        table.add_column("Max Length", justify="right")
        table.add_column("Type", style="green")

        ct = existing_schemas.get(schema_name, {}).get("column_types", {})
        # Show top columns by size and some small ones
        sorted_cols = sorted(col_maxes.items(), key=lambda x: -x[1])
        for col, max_len in sorted_cols[:15]:
            col_type = ct.get(col, f"VARCHAR({max(min_length, math.ceil(max_len * margin))})")
            table.add_row(col, str(max_len), col_type)
        if len(sorted_cols) > 15:
            table.add_row(f"... and {len(sorted_cols) - 15} more", "", "")

        console.print(table)


def main():
    """Entry point."""
    cli()


if __name__ == "__main__":
    main()
