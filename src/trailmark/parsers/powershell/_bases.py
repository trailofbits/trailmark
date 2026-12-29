"""Resolve written PowerShell class bases separately from runtime command lookup."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from tree_sitter import Node

from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import SourceLocation
from trailmark.parsers._common import make_location, node_text
from trailmark.parsers._simple import first_child_type


def _first_base(node: Node) -> Node | None:
    """Only the first type can be a class. Ignore names inside recovery fragments."""
    header = []
    for child in node.children:
        if child.type == "comment":
            continue
        header.append(child)
        if len(header) == 4:
            break
    if (
        len(header) == 4
        and [child.type for child in header[:3]] == ["simple_name", ":", "simple_name"]
        and header[3].type in {",", "{"}
        and not any(child.is_missing for child in header)
    ):
        return header[2]
    return None


def _modules(
    root: Node, path: str, directives: dict[int, tuple[int, str | None]]
) -> tuple[str, ...]:
    """Only leading standalone literal using-module statements can import classes."""
    statements = first_child_type(root, {"statement_list"})
    if not statements or first_child_type(root, {"param_block"}):
        return ()
    paths: set[str] = set()
    consumed = 0
    for statement in statements.named_children:
        if statement.type in {"comment", "empty_statement"}:
            continue
        directive = directives.get(statement.start_byte)
        if directive is None:
            break
        end, specifier = directive
        if end != statement.end_byte or not specifier or statement.has_error:
            return ()
        consumed += 1
        relative = specifier.replace("\\", "/")
        if not relative.startswith(("./", "../")) or not relative.lower().endswith(".psm1"):
            return ()
        paths.add(os.path.abspath(Path(path).parent / relative))
    return tuple(sorted(paths)) if consumed == len(directives) else ()


@dataclass(frozen=True)
class _Base:
    owner: str
    name: str
    location: SourceLocation
    paths: tuple[str, ...]


class ClassBases:
    """Keep only source declarations and their lookup scopes until directory linking."""

    def __init__(self) -> None:
        self._files: dict[str, dict[str, str | None]] = {}
        self._bases: list[_Base] = []

    def collect(
        self,
        graph: CodeGraph,
        root: Node,
        declarations: list[tuple[Node, str]],
        directives: dict[int, tuple[int, str | None]],
    ) -> None:
        path = os.path.abspath(graph.root_path)
        symbols = self._files[path] = {}
        statements = first_child_type(root, {"statement_list"})
        for node, owner in declarations:
            name = graph.nodes[owner].name.casefold()
            if name in symbols or node.parent != statements:
                symbols[name] = None
            else:
                symbols[name] = owner

        imports = _modules(root, path, directives)
        earlier: set[str] = set()
        for node, owner in declarations:
            unit = graph.nodes[owner]
            if symbols[unit.name.casefold()] != owner:
                continue
            if (base := _first_base(node)) is not None:
                name = node_text(base).casefold()
                # Even a later local class shadows imports, but it isn't available yet.
                paths = imports
                if name in symbols:
                    paths = (path,) if name in earlier else ()
                if paths:
                    self._bases.append(
                        _Base(owner, name, make_location(base, graph.root_path), paths)
                    )
            earlier.add(unit.name.casefold())

    def link(self, graph: CodeGraph) -> None:
        for base in self._bases:
            if not all(path in self._files for path in base.paths):
                continue
            candidates = [
                self._files[path][base.name]
                for path in base.paths
                if base.name in self._files[path]
            ]
            if len(candidates) == 1 and (target := candidates[0]) and target != base.owner:
                graph.edges.append(
                    CodeEdge(
                        base.owner,
                        target,
                        EdgeKind.INHERITS,
                        EdgeConfidence.INFERRED,
                        base.location,
                    )
                )
