"""Resolve portable source identities from a graph's persisted root manifest."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from trailmark.models.graph import CodeGraph


def _absolute(path: str) -> Path:
    """Normalize lexically without requiring historical source files to exist."""
    return Path(os.path.abspath(path))


def source_roots(graph: CodeGraph) -> tuple[tuple[str, Path], ...]:
    """Return persisted named roots, falling back to an ordinary graph's primary root."""
    roots = cast(list[dict[str, str]], graph.source_policy.get("roots", []))
    if roots:
        return tuple((root["name"], _absolute(root["path"])) for root in roots)
    return (("root", _absolute(graph.root_path)),) if graph.root_path else ()


def source_path_key(graph: CodeGraph, file_path: str) -> tuple[str, str]:
    """Identify an owned source file without consulting parser context or the filesystem.

    The file manifest determines ownership when roots overlap. Call-site receipts
    cover historical single-file graphs whose primary root was not recorded.
    Files outside all recorded roots raise rather than aliasing by basename.
    """
    path = _absolute(file_path)
    roots = source_roots(graph)
    owned = _owned_path(graph, roots, path)
    if owned is not None:
        return owned
    observed = next(
        (
            site.source_key
            for site in graph.call_sites.values()
            if _absolute(site.location.file_path) == path
        ),
        None,
    )
    if observed is not None:
        return observed
    if not roots and not Path(file_path).is_absolute() and ".." not in Path(file_path).parts:
        return "root", Path(file_path).as_posix()
    raise ValueError(f"Source path is outside the graph's recorded roots: {file_path}")


def _owned_path(
    graph: CodeGraph, roots: tuple[tuple[str, Path], ...], path: Path
) -> tuple[str, str] | None:
    files = cast(list[dict[str, str]], graph.source_policy.get("files", []))
    owner = next((file["root"] for file in files if _absolute(file["path"]) == path), None)
    return _root_key(roots, path, owner)


def _root_key(
    roots: tuple[tuple[str, Path], ...], path: Path, owner: str | None
) -> tuple[str, str] | None:
    for name, root in roots:
        if owner is not None and name != owner:
            continue
        if path == root:
            return name, path.name
        if path.is_relative_to(root):
            return name, path.relative_to(root).as_posix()
    return None
