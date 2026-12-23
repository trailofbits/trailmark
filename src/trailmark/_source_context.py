"""Parse-time file identities shared by parsers and deferred call sites."""

from __future__ import annotations

import os
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class _DirectorySources:
    root: Path
    owners: dict[Path, str]
    module_ids: dict[Path, str]
    defer_proxies: bool


_DIRECTORY_SOURCES: ContextVar[_DirectorySources | None] = ContextVar(
    "_DIRECTORY_SOURCES", default=None
)


def _absolute_lexical_path(path: Path) -> Path:
    """Return an absolute path without resolving symlink targets."""
    return Path(os.path.abspath(path))


def source_path_key(file_path: str, root_path: str) -> tuple[str, str]:
    """Use the planned root even while a per-file graph still names the file as its root."""
    path = _absolute_lexical_path(Path(file_path))
    sources = _DIRECTORY_SOURCES.get()
    root = sources.root if sources is not None else _absolute_lexical_path(Path(root_path))
    relative = path.name if path == root else path.relative_to(root).as_posix()
    return "root", relative
