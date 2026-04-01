"""Utility functions for the Telecom ETL pipeline."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from pathlib import Path
from typing import Optional


def compute_file_checksum(path: Path, algorithm: str = "sha256") -> str:
    """Compute checksum for a file.

    Args:
        path: Path to the file.
        algorithm: Hash algorithm to use (default: sha256).

    Returns:
        Hexadecimal digest string.
    """
    hasher = hashlib.new(algorithm)
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def normalize_header(value: str) -> str:
    """Normalize a header value for use as a column name.

    - Strips accents and non-ASCII characters
    - Replaces spaces with underscores
    - Removes special characters except underscore and hyphen
    - Converts to lowercase

    Args:
        value: Raw header string.

    Returns:
        Normalized header string.
    """
    # Strip accents
    ascii_value = (
        unicodedata.normalize("NFKD", value)
        .encode("ascii", "ignore")
        .decode("ascii")
    )
    # Remove special characters except alphanumeric, underscore, hyphen, space
    ascii_value = re.sub(r"[^\w\s-]", "", ascii_value)
    # Replace whitespace with underscore and collapse multiple underscores
    ascii_value = re.sub(r"\s+", "_", ascii_value).strip("_")
    ascii_value = re.sub(r"_+", "_", ascii_value)
    return ascii_value.lower() if ascii_value else "column"


def normalize_headers(headers: list[str]) -> list[str]:
    """Normalize a list of headers, ensuring uniqueness.

    Args:
        headers: List of raw header strings.

    Returns:
        List of normalized, unique header strings.
    """
    seen: dict[str, int] = {}
    result: list[str] = []

    for idx, header in enumerate(headers, start=1):
        normalized = normalize_header(header)
        if not normalized:
            normalized = f"column_{idx}"

        base = normalized
        count = seen.get(base, 0)
        if count:
            normalized = f"{base}_{count + 1}"
        seen[base] = count + 1
        result.append(normalized)

    return result


def sanitize_identifier(value: str) -> str:
    """Sanitize a string for use as a database identifier.

    Args:
        value: Raw string to sanitize.

    Returns:
        Safe identifier string.
    """
    sanitized = re.sub(r"[^0-9A-Za-z_]", "_", value)
    sanitized = re.sub(r"_+", "_", sanitized).strip("_")
    if not sanitized:
        sanitized = "table"
    if sanitized[0].isdigit():
        sanitized = f"t_{sanitized}"
    return sanitized.lower()


def extract_flow_token(stem: str) -> str:
    """Extract a flow identifier from a filename stem.

    Args:
        stem: Filename without extension.

    Returns:
        Uppercase flow token.
    """
    match = re.match(r"[A-Za-z0-9_]+", stem)
    token = match.group(0) if match else stem
    if not token:
        return "FLOW"

    parts = token.split("_")
    # Remove trailing numeric/date segments (any pure numeric parts from end)
    while parts and parts[-1].isdigit():
        parts.pop()
    token = "_".join(parts) if parts else token

    cleaned = token.strip("_")
    # Also remove any remaining trailing date patterns like YYYYMMDD
    cleaned = re.sub(r"\d{4,}$", "", cleaned).strip("_")
    return cleaned.upper() if cleaned else "FLOW"


def extract_date_token(stem: str) -> Optional[str]:
    """Extract a date token from a filename stem.

    Looks for patterns like YYYYMMDD or YYYYMM in the filename.

    Args:
        stem: Filename without extension.

    Returns:
        Date token string or None if not found.
    """
    # Look for 6-8 digit sequences
    for match in re.finditer(r"(\d{6,})", stem):
        token = match.group(1)
        if len(token) >= 8:
            return token[:8]
        if len(token) >= 6:
            return token

    # Try YYYY_MM_DD pattern
    alt = re.search(r"(\d{4})_(\d{1,2})_(\d{1,2})", stem)
    if alt:
        year, month, day = alt.groups()
        return f"{year}{int(month):02d}{int(day):02d}"

    return None


def detect_delimiter(lines: list[str], candidates: tuple[str, ...] = (",", ";", "|")) -> str:
    """Detect the most likely delimiter in a list of lines.

    Args:
        lines: Sample lines from the file.
        candidates: Delimiter characters to consider.

    Returns:
        Best matching delimiter.

    Raises:
        ValueError: If no delimiter could be detected.
    """
    best_delimiter = None
    best_score = -1

    for candidate in candidates:
        score = 0
        counts = []
        for line in lines:
            count = line.count(candidate)
            counts.append(count)
            score = max(score, count)

        # Prefer delimiters with consistent counts across lines
        if counts and score > best_score:
            # Check consistency
            non_zero = [c for c in counts if c > 0]
            if non_zero:
                avg = sum(non_zero) / len(non_zero)
                variance = sum((c - avg) ** 2 for c in non_zero) / len(non_zero)
                # Lower variance = more consistent = better
                if variance < 10:  # Reasonable threshold
                    best_score = score
                    best_delimiter = candidate

    if not best_delimiter:
        # Fallback to simple max count
        for candidate in candidates:
            score = max((line.count(candidate) for line in lines), default=0)
            if score > best_score:
                best_score = score
                best_delimiter = candidate

    if not best_delimiter:
        raise ValueError(f"Unable to detect delimiter from candidates: {candidates}")

    return best_delimiter


def looks_like_header(row: list[str], min_alpha_cells: int = 2, alpha_ratio: float = 0.4) -> bool:
    """Determine if a row looks like a header row.

    A header row typically has:
    - Multiple cells with alphabetic characters
    - A good ratio of alphabetic to total cells
    - Not predominantly numeric values

    Args:
        row: List of cell values.
        min_alpha_cells: Minimum cells that must contain letters.
        alpha_ratio: Minimum ratio of cells with letters.

    Returns:
        True if the row appears to be a header.
    """
    non_empty = [cell for cell in row if cell.strip()]
    if not non_empty or len(non_empty) < min_alpha_cells:
        return False

    alpha_count = sum(1 for cell in non_empty if any(c.isalpha() for c in cell))
    numeric_count = sum(1 for cell in non_empty if is_numeric(cell))

    ratio = alpha_count / len(non_empty)
    return alpha_count > 0 and ratio >= alpha_ratio and numeric_count < len(non_empty)


def is_numeric(value: str) -> bool:
    """Check if a string value is numeric.

    Args:
        value: String to check.

    Returns:
        True if the value can be parsed as a number.
    """
    value = value.strip()
    if not value:
        return False
    try:
        float(value.replace(",", "."))
        return True
    except ValueError:
        return False


def chunk_iterator(iterable, chunk_size: int):
    """Split an iterable into chunks of a given size.

    Args:
        iterable: Any iterable.
        chunk_size: Maximum items per chunk.

    Yields:
        Lists of items, each with at most chunk_size elements.
    """
    chunk = []
    for item in iterable:
        chunk.append(item)
        if len(chunk) >= chunk_size:
            yield chunk
            chunk = []
    if chunk:
        yield chunk
