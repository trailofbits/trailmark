"""Resolve Protobuf field and RPC types in the scope of their declaring file."""

from __future__ import annotations

from dataclasses import dataclass, field

from trailmark.models.edges import CodeEdge, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, NodeKind


@dataclass(frozen=True)
class TypeUse:
    owner: CodeUnit
    name: str
    spelling: str


@dataclass
class Schema:
    """Retain file-local facts before files in the same package merge."""

    package: str
    imports: list[str]
    public_imports: list[str] = field(default_factory=list)
    declarations: list[CodeUnit] = field(default_factory=list)
    uses: list[TypeUse] = field(default_factory=list)

    def qualify(self, unit: CodeUnit) -> str:
        # A file without a package uses a path-based graph ID, but declares root names.
        local = unit.id.partition(":")[2]
        return f"{self.package}.{local}" if self.package else local


def _visible_types(path: str, schemas: dict[str, Schema]) -> dict[str, CodeUnit | None]:
    """Include direct dependencies, then only their public reexports."""
    symbols: dict[str, CodeUnit | None] = {}
    pending = [path]
    seen = set()
    while pending:
        current = pending.pop()
        if current in seen or current not in schemas:
            continue
        seen.add(current)
        schema = schemas[current]
        pending.extend(schema.imports if current == path else schema.public_imports)
        package = schema.package
        while package:
            symbols[package] = None
            package = package.rpartition(".")[0]
        for unit in schema.declarations:
            name = schema.qualify(unit)
            symbols[name] = None if name in symbols else unit
    return symbols


def _resolve(name: str, scope: str, symbols: dict[str, CodeUnit | None]) -> CodeUnit | None:
    if name.startswith("."):
        return symbols.get(name[1:])
    # Once the first component binds, a missing member cannot fall through
    # to a declaration of the same name in an enclosing scope.
    first = name.partition(".")[0]
    while scope:
        if f"{scope}.{first}" in symbols:
            return symbols.get(f"{scope}.{name}")
        scope = scope.rpartition(".")[0]
    return symbols.get(name)


def link_types(graph: CodeGraph, schemas: dict[str, Schema]) -> None:
    for path, schema in schemas.items():
        symbols = _visible_types(path, schemas)
        linked = set()
        for use in schema.uses:
            scope = schema.qualify(use.owner).rpartition(".")[0]
            target = _resolve(use.name, scope, symbols)
            if target is None or (use.owner.id, target.id) in linked:
                continue
            # A conflicting declaration can replace a graph ID during file merging.
            if graph.nodes[use.owner.id] is not use.owner or graph.nodes[target.id] is not target:
                continue
            if target.kind == NodeKind.ENUM and dict(use.owner.attributes)["schema_role"] == "rpc":
                continue
            linked.add((use.owner.id, target.id))
            graph.edges.append(
                CodeEdge(
                    source_id=use.owner.id,
                    target_id=target.id,
                    kind=EdgeKind.TYPE_USES,
                    attributes=(("type_name", use.spelling),),
                )
            )
