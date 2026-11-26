"""Orphaned download cleanup utility for disk space protection."""

import os
import time
from pathlib import Path
from typing import Optional, Union

from config import config as global_config
from helpers.logger import setup_logger

logger = setup_logger("cleanup")

PROTECTED_FILENAMES = frozenset({"cache.db", "cache.db-wal", "cache.db-shm", ".gitignore"})


def cleanup_orphaned_downloads(
    download_dir: Optional[Union[str, Path]] = None,
    max_age_seconds: int = 1800,
) -> int:
    """Scans the downloads directory and worker subdirectories, removing stale files and empty worker dirs.

    Args:
        download_dir: Target directory path (defaults to config.download_dir).
        max_age_seconds: Threshold age in seconds (default: 30 minutes / 1800s).

    Returns:
        Number of orphaned files successfully removed.
    """
    target_dir = Path(download_dir) if download_dir else Path(global_config.download_dir)
    if not target_dir.exists() or not target_dir.is_dir():
        return 0

    now = time.time()
    removed_count = 0

    # Recursively inspect files across root and worker_<pid> subdirectories
    for file_path in target_dir.rglob("*"):
        if file_path.is_symlink() or not file_path.is_file():
            continue

        if file_path.name in PROTECTED_FILENAMES:
            continue

        try:
            mtime = file_path.stat().st_mtime
            age = now - mtime
            if age > max_age_seconds:
                file_path.unlink(missing_ok=True)
                removed_count += 1
                logger.info(f"Removed orphaned file ({age:.0f}s old): {file_path.name}")
        except Exception as exc:
            logger.warning(f"Could not inspect or delete {file_path.name}: {exc}")

    # Prune empty stale worker_* subdirectories while preserving current process directory
    current_worker_dir = f"worker_{os.getpid()}"
    for subdir in target_dir.iterdir():
        if not subdir.is_dir() or not subdir.name.startswith("worker_"):
            continue
        if subdir.name == current_worker_dir:
            continue
        try:
            if not any(subdir.iterdir()):
                subdir.rmdir()
                logger.debug(f"Removed empty worker directory: {subdir.name}")
        except Exception as exc:
            logger.debug(f"Could not remove worker directory {subdir.name}: {exc}")

    return removed_count
