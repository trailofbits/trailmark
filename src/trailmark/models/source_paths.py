"""Resolve portable source identities from persisted source-selection manifests."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, cast

from trailmark.models.constraints import _validate_source_key
from trailmark.models.graph import source_manifests

if TYPE_CHECKING:
    from trailmark.models.graph import CodeGraph


def _absolute(path: str) -> Path:
    """Normalize lexically without requiring historical source files to exist."""
    return Path(os.path.abspath(path))


class SourcePathIndex:
    """Index one operation's source ownership without caching a mutable graph."""

    def __init__(self, graph: CodeGraph) -> None:
        manifests = source_manifests(graph)
        roots: dict[str, Path] = {}
        for manifest in manifests:
            for root in cast(list[dict[str, str]], manifest.get("roots", [])):
                name, path = root["name"], _absolute(root["path"])
                _validate_source_key((name, "source"))
                if name in roots and roots[name] != path:
                    raise ValueError(f"Conflicting source root name: {name}")
                roots[name] = path
        declared = bool(roots)
        if not roots and graph.root_path:
            roots["root"] = _absolute(graph.root_path)
        self.roots = tuple(roots.items())
        self._roots = roots
        self._keys: dict[Path, tuple[str, str]] = {}
        self._paths: dict[tuple[str, str], str] = {}
        self._index_files(manifests)
        for site in graph.call_sites.values():
            path = _absolute(site.location.file_path)
            if declared and self._key_in_root(path, site.source_key[0]) != site.source_key:
                raise ValueError("Call-site source ownership differs from its named root")
            self._record(path, site.source_key, site.location.file_path)
        for display in graph.source_digests:
            path = _absolute(display)
            key = self._keys.get(path) or _root_key(self.roots, path)
            if key is not None:
                self._record(path, key, display)

    def _index_files(self, manifests: list[dict[str, object]]) -> None:
        owners: dict[Path, str] = {}
        for manifest in manifests:
            for file in cast(list[dict[str, str]], manifest.get("files", [])):
                # Skipped decisions do not assign ownership of inspected evidence.
                if file.get("status") == "skipped":
                    continue
                path, owner = _absolute(file["path"]), file["root"]
                previous = owners.get(path)
                if previous is not None and owner != previous:
                    raise ValueError(f"Conflicting source file ownership: {path}")
                owners[path] = owner
        for path, owner in owners.items():
            key = self._key_in_root(path, owner)
            if key is None:
                raise ValueError(f"Source file ownership is outside its named root: {path}")
            self._record(path, key, str(path))

    def _key_in_root(self, path: Path, owner: str) -> tuple[str, str] | None:
        root = self._roots.get(owner)
        return _root_key(((owner, root),), path) if root is not None else None

    def _record(self, path: Path, key: tuple[str, str], display: str) -> None:
        previous = self._keys.get(path)
        if previous is not None and previous != key:
            raise ValueError(f"Conflicting source file ownership: {path}")
        observed = self._paths.get(key)
        if observed is not None and _absolute(observed) != path:
            raise ValueError(f"Conflicting source key ownership: {key}")
        self._keys[path] = key
        self._paths[key] = display

    def key(self, file_path: str) -> tuple[str, str]:
        """Identify a source without consulting live files or discarding root names."""
        path = _absolute(file_path)
        observed = self._keys.get(path)
        if observed is not None:
            return observed
        key = _root_key(self.roots, path)
        if key is not None:
            return key
        if (
            not self.roots
            and not Path(file_path).is_absolute()
            and ".." not in Path(file_path).parts
        ):
            return "root", Path(file_path).as_posix()
        raise ValueError(f"Source path is outside the graph's recorded roots: {file_path}")

    def path(self, key: tuple[str, str]) -> str:
        """Resolve an owned source key, retaining paths of missing historical evidence."""
        _validate_source_key(key)
        observed = self._paths.get(key)
        if observed is not None:
            return observed
        root = self._roots.get(key[0])
        if root is None:
            raise ValueError(f"Unknown claim evidence root: {key[0]}")
        path = root / key[1]
        if path in self._keys and self._keys[path] != key:
            raise ValueError("Claim evidence source ownership differs from its named root")
        return str(path)


def source_roots(graph: CodeGraph) -> tuple[tuple[str, Path], ...]:
    """Return persisted named roots, including components of already-merged graphs."""
    return SourcePathIndex(graph).roots


def source_path_key(graph: CodeGraph, file_path: str) -> tuple[str, str]:
    """Identify one source; batch operations should reuse a ``SourcePathIndex``."""
    return SourcePathIndex(graph).key(file_path)


def _root_key(roots: tuple[tuple[str, Path], ...], path: Path) -> tuple[str, str] | None:
    for name, root in roots:
        if path == root:
            return name, path.name
        if path.is_relative_to(root):
            return name, path.relative_to(root).as_posix()
    return None
