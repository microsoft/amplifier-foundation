"""Frozen historical I/O from Foundation 99fdb524037fb998b9c36355315e66a3052b662f.

Only synthetic native regression controls import this module. Function bytes are
checked by test_windows_session_ownership; current production changes must not
rewrite this baseline or turn an old failure into claimed historical success.
"""
from __future__ import annotations

import contextlib
import json
import shutil
import tempfile
from pathlib import Path
from typing import Any, Iterator


def _write_atomic(
    path: Path,
    content: str | bytes,
    *,
    mode: str = "w",
    encoding: str | None = "utf-8",
) -> None:
    """Write file atomically using temp file + rename pattern.

    This ensures the file is never partially written - either the
    old content exists or the new content exists, never a mix.

    Args:
        path: Target file path
        content: Content to write
        mode: Write mode ("w" for text, "wb" for binary)
        encoding: Encoding for text mode (ignored for binary)

    Raises:
        OSError: If write or rename fails
    """
    # Ensure parent directory exists
    path.parent.mkdir(parents=True, exist_ok=True)

    temp_path: Path | None = None
    try:
        # Create temp file in same directory (same filesystem for atomic rename)
        with tempfile.NamedTemporaryFile(
            mode=mode,
            encoding=encoding if "b" not in mode else None,
            dir=path.parent,
            prefix=f".{path.stem}_",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            temp_path = Path(tmp_file.name)
            tmp_file.write(content)
            tmp_file.flush()

        # File is now closed, safe to rename on Windows
        # Atomic rename (works cross-platform)
        temp_path.replace(path)

    except Exception as e:
        # Clean up temp file on failure
        if temp_path:
            with contextlib.suppress(Exception):
                temp_path.unlink()
        raise OSError(f"Failed to write atomically to {path}: {e}") from e


def write_with_backup(
    path: Path,
    content: str | bytes,
    *,
    backup_suffix: str = ".backup",
    mode: str = "w",
    encoding: str | None = "utf-8",
) -> None:
    """Write file with backup of previous version.

    Creates a backup before writing, enabling recovery if the new
    write is corrupted or interrupted.

    Based on app-cli's SessionStore backup pattern.

    Args:
        path: Target file path
        content: Content to write
        backup_suffix: Suffix for backup file (default: ".backup")
        mode: Write mode ("w" for text, "wb" for binary)
        encoding: Encoding for text mode

    Example:
        # Creates config.json.backup before writing config.json
        write_with_backup(Path("config.json"), json.dumps(config))
    """
    backup_path = path.with_suffix(path.suffix + backup_suffix)

    # Create backup if file exists (best effort - don't fail the write)
    if path.exists():
        with contextlib.suppress(Exception):
            shutil.copy2(path, backup_path)

    # Write atomically
    _write_atomic(path, content, mode=mode, encoding=encoding)


def read_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    """Yield parsed JSON objects from a JSONL file.

    - Opens the file with UTF-8 encoding.
    - Skips blank lines silently.
    - Skips lines that cannot be parsed as JSON silently.

    Args:
        path: Path to the JSONL file to read.

    Yields:
        Parsed dict objects, one per valid JSON line.
    """
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                yield json.loads(stripped)
            except json.JSONDecodeError:
                continue
