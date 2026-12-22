"""Dafny declaration relationships that depend on a resolved receiver."""

from collections import defaultdict
from dataclasses import replace
from typing import override

from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, NodeKind
from trailmark.parsers._formal_linking import FormalSymbols, LinkedReference, link_symbols


def _constructor(unit: CodeUnit) -> bool:
    return (
        unit.kind == NodeKind.METHOD
        and dict(unit.attributes).get("declaration_role") == "constructor"
    )


def _resolve_members(graph: CodeGraph, references: list[LinkedReference]) -> list[LinkedReference]:
    constructors: dict[tuple[str, str], set[str]] = defaultdict(set)
    for edge in graph.edges:
        if edge.kind == EdgeKind.CONTAINS and _constructor(unit := graph.nodes[edge.target_id]):
            constructors[edge.source_id, unit.name].add(unit.id)

    result = []
    for reference in references:
        edge = reference.edge
        if edge.kind != EdgeKind.REFERENCES:
            result.append(reference)
            continue
        target = graph.nodes[edge.target_id]
        context = dict(edge.attributes).get("reference_context")
        if context == "extends":
            if target.kind == NodeKind.TRAIT and edge.source_id != target.id:
                result.append(replace(reference, edge=replace(edge, kind=EdgeKind.INHERITS)))
        elif context == "refinement":
            if target.kind == NodeKind.NAMESPACE and edge.source_id != target.id:
                result.append(reference)
        elif reference.field is None:
            result.append(reference)
        elif target.kind == NodeKind.CLASS:
            # Keep the class reference. A default or generic named constructor
            # must be an explicit, unique member of this exact class.
            result.append(replace(reference, application=False))
            candidates = constructors.get((target.id, reference.field), set())
            if len(candidates) == 1:
                call = replace(edge, target_id=next(iter(candidates)))
                result.append(replace(reference, edge=call))
        elif _constructor(target) and reference.field == "<constructor>":
            # In new C.Init(...) the qualified name resolves directly to Init.
            result.append(reference)
    return result


class _DafnySymbols(FormalSymbols):
    @override
    def linked_references(self) -> list[LinkedReference]:
        # A refining module sees its parent's opened imports. They do not
        # become public exports of the parent or of other modules in its file.
        self.children: dict[str, list[CodeUnit]] = defaultdict(list)
        self.parents: dict[str, str] = {}
        self.inherited: dict[str, set[str]] = {}
        opened: dict[str, set[str]] = defaultdict(set)
        for edge in self.graph.edges:
            if edge.kind == EdgeKind.CONTAINS:
                self.children[edge.source_id].append(self.graph.nodes[edge.target_id])
            elif edge.kind == EdgeKind.IMPORTS and dict(edge.attributes).get("opened"):
                unit = self.graph.nodes[edge.target_id]
                if unit.kind == NodeKind.NAMESPACE:
                    opened[edge.source_id].add(str(dict(unit.attributes)["qualified_name"]))
            elif dict(edge.attributes).get("reference_context") == "refinement":
                pending = self.graph._parse_state.reference(edge)
                if pending and pending.lookup:
                    parent = super().resolve(edge, [list(tier) for tier in pending.lookup.tiers])
                    if parent and parent != edge.source_id:
                        self.parents[edge.source_id] = parent
        for child, parent in self.parents.items():
            if parent not in opened:
                continue
            owners = [child]
            while owners:
                owner = owners.pop()
                self.inherited[owner] = opened[parent]
                owners.extend(u.id for u in self.children[owner] if u.kind != NodeKind.NAMESPACE)
        return _resolve_members(self.graph, super().linked_references())

    @override
    def resolve(self, edge: CodeEdge, tiers: list[list[str]]) -> str | None:
        inherited = self.inherited.get(edge.source_id)
        if inherited and tiers:
            attrs = dict(edge.attributes)
            name = attrs.get("spelling")
            if name in tiers[-1] and attrs.get("reference_context") != "refinement":
                tiers[-1].extend(f"{module}.{name}" for module in sorted(inherited))
        return super().resolve(edge, tiers)

    def _members(self, owner: str) -> dict[str, CodeUnit]:
        grouped: dict[str, list[CodeUnit]] = defaultdict(list)
        for unit in self.children[owner]:
            grouped[unit.name].append(unit)
        return {name: units[0] for name, units in grouped.items() if len(units) == 1}

    @override
    def correspondence(self) -> list[CodeEdge]:
        # Keep contracts on the declaration that spelled them. Connect each
        # matching declaration to its explicit refinement, never to a sibling.
        result = []
        pending = list(self.parents.items())
        while pending:
            child, parent = pending.pop()
            originals = self._members(parent)
            for name, new in self._members(child).items():
                old = originals.get(name)
                if old is None or old.kind != new.kind:
                    continue
                if new.kind in {NodeKind.CLASS, NodeKind.TRAIT}:
                    pending.append((new.id, old.id))
                elif new.kind not in {NodeKind.FUNCTION, NodeKind.METHOD}:
                    continue
                if len(old.parameters) != len(new.parameters) or (
                    dict(old.attributes).get("declaration_role")
                    != dict(new.attributes).get("declaration_role")
                ):
                    continue
                result.append(
                    CodeEdge(
                        old.id,
                        new.id,
                        EdgeKind.CORRESPONDS_TO,
                        EdgeConfidence.INFERRED,
                        old.location,
                    )
                )
        return result


def link_dafny(graph: CodeGraph) -> None:
    link_symbols(graph, symbol_table=_DafnySymbols)
