"""Small, cached path helpers for per-node loops."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=65536)
def lower_suffix(path: str) -> str:
    """``Path(path).suffix.lower()``, memoized: analyses ask once per node, not per file."""
    return Path(path).suffix.lower()
