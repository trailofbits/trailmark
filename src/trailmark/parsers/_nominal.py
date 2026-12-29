"""Bounded name resolution for direct supertype declarations."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from tree_sitter import Node

from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, NodeKind, SourceLocation
from trailmark.parsers._common import first_child_by_type, make_location, node_text

type _Symbols = dict[str, CodeUnit | None]
_NOMINAL_KINDS = {NodeKind.CLASS, NodeKind.STRUCT, NodeKind.INTERFACE, NodeKind.ENUM}


def _declare(symbols: _Symbols, name: str, unit: CodeUnit | None) -> None:
    # Preserve collisions and unsupported declarations as blockers.
    symbols[name] = None if name in symbols else unit


def type_parameters(node: Node) -> set[str]:
    """Only the names declared by this header can shadow a base name."""
    parameters = first_child_by_type(node, "type_parameters")
    if parameters is None:
        return set()
    return {
        node_text(name)
        for parameter in parameters.named_children
        if parameter.type == "type_parameter"
        and (name := first_child_by_type(parameter, "type_identifier")) is not None
    }


@dataclass(frozen=True)
class _Base:
    owner: CodeUnit
    name: str
    scopes: tuple[str, ...]
    location: SourceLocation
    kind: EdgeKind | None

    def relationship(self, target: CodeUnit, language: str) -> EdgeKind | None:
        """Dart names the operation. Kotlin and Swift require the target declaration."""
        if language == "dart":
            return self.kind
        if target.kind == NodeKind.INTERFACE:
            actual = (
                EdgeKind.INHERITS if self.owner.kind == NodeKind.INTERFACE else EdgeKind.IMPLEMENTS
            )
        elif self.owner.kind == target.kind == NodeKind.CLASS and "kotlin_object" not in dict(
            target.attributes
        ):
            actual = EdgeKind.INHERITS
        else:
            return None
        return actual if self.kind is None or self.kind == actual else None


class NominalBases:
    """Collect file-local names and visible exports for one parser invocation."""

    def __init__(self) -> None:
        self._locals: dict[str, _Symbols] = {}
        self._exports: dict[str, _Symbols] = {}
        self._bases: list[_Base] = []

    def declarations(
        self,
        graph: CodeGraph,
        module_id: str,
        scope: str | None,
        headers: Iterable[tuple[Node, str, bool]],
    ) -> Iterator[tuple[Node, CodeUnit]]:
        """Index top-level headers before reading any bases, regardless of source order."""
        local = self._locals[graph.root_path] = {}
        exports = self._exports.setdefault(scope, {}) if scope is not None else None
        definitions = []
        for node, name, public in headers:
            unit = graph.nodes.get(f"{module_id}:{name}")
            if (
                unit is None
                or unit.kind not in _NOMINAL_KINDS
                or unit.location != make_location(node, graph.root_path)
            ):
                unit = None
            _declare(local, name, unit)
            if public and exports is not None:
                _declare(exports, name, unit)
            definitions.append((node, name))
        for node, name in definitions:
            if (owner := local[name]) is not None:
                yield node, owner

    def add(
        self,
        owner: CodeUnit,
        name: str,
        location: SourceLocation,
        scopes: tuple[str, ...],
        *,
        imported: bool = False,
        kind: EdgeKind | None = None,
    ) -> None:
        if not imported and name in self._locals[owner.location.file_path]:
            scopes = ()
        elif not scopes:
            return
        self._bases.append(_Base(owner, name, scopes, location, kind))

    def _target(self, base: _Base) -> CodeUnit | None:
        if not base.scopes:
            return self._locals[base.owner.location.file_path][base.name]
        candidates = []
        for scope in base.scopes:
            symbols = self._exports.get(scope)
            if symbols is None:
                return None
            if base.name in symbols:
                candidates.append(symbols[base.name])
        return candidates[0] if len(candidates) == 1 else None

    def link(self, graph: CodeGraph) -> None:
        """Emit only direct, uniquely resolved relationships between inspected types."""
        for base in self._bases:
            target = self._target(base)
            owner = base.owner
            if (
                target is None
                or target.id == owner.id
                or owner.id not in graph.nodes
                or target.id not in graph.nodes
            ):
                continue
            if (kind := base.relationship(target, graph.language)) is not None:
                graph.edges.append(
                    CodeEdge(owner.id, target.id, kind, EdgeConfidence.INFERRED, base.location)
                )
