"""Private lookup state carried through source-graph merges, never exported."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from itertools import count
from typing import Literal

from trailmark.models.constraints import CallSite
from trailmark.models.edges import CodeEdge
from trailmark.models.nodes import Attribute, NodeKind, SourceLocation

_REFERENCE_IDS = count()


@dataclass(frozen=True)
class Lookup:
    tiers: tuple[tuple[str, ...], ...]
    position: tuple[int, int] = (0, 0)
    atomic: bool = False
    group: str | None = None


@dataclass(frozen=True)
class ContractHook:
    """A declaration marker keyed by the source span of its graph owner."""

    rule: Literal["sui.init", "solidity.getter"]
    kind: NodeKind
    location: SourceLocation
    symbol: str
    details: tuple[Attribute, ...]


@dataclass(frozen=True)
class ArgumentScope:
    callee: int | None
    argument: int | str | None
    parent: str | None


@dataclass(frozen=True)
class PendingReference:
    lookup: Lookup | None = None
    receiver: Lookup | None = None
    field: str | None = None
    application: bool = False
    bound_application: bool = False
    position: int | None = None
    enclosing: str | None = None


@dataclass(frozen=True)
class NativeInitializer:
    """One explicit startup marker, keyed by the full span of its implementation."""

    language: str
    name: str
    location: SourceLocation
    conditional: bool
    attribute: str | None = None
    category: str | None = None


@dataclass(frozen=True)
class SQLTrigger:
    """One PostgreSQL registration in a top-level statement."""

    location: SourceLocation
    name: str
    relation: str
    symbol: str
    argument_count: int
    schema: str | None
    function: str


@dataclass(frozen=True)
class SQLFunction:
    """An inspected zero-argument function that can affect trigger lookup."""

    schema: str
    name: str
    returns_trigger: bool


@dataclass(frozen=True)
class CExportFacts:
    """Export syntax of one C-family callable declaration, independent of its unit."""

    markers: tuple[str, ...]
    qualified: bool
    static: bool
    extern_c: bool


@dataclass
class ObjCTypeScope:
    """Declarations and written base names in one Objective-C translation unit."""

    imports: dict[str, int] = field(default_factory=dict)
    declarations: dict[str, tuple[int, int] | None] = field(default_factory=dict)
    implementations: dict[str, tuple[int, int] | None] = field(default_factory=dict)
    forwards: dict[str, tuple[int, int]] = field(default_factory=dict)
    macros: dict[str, int] = field(default_factory=dict)
    bases: list[CodeEdge] = field(default_factory=list)
    guarded_owners: set[SourceLocation] = field(default_factory=set)
    guarded_targets: dict[SourceLocation, str] = field(default_factory=dict)


@dataclass(frozen=True)
class CDeclarationIndex:
    """Callable declarations of one file's unmodified parse, keyed by 1-based start point.

    ``digest`` is the SHA-256 of the exact bytes that ``grammar`` parsed, so a
    consumer can prove it would parse the same tree before reusing the facts.
    """

    grammar: str
    digest: bytes
    facts: dict[tuple[int, int], CExportFacts]


@dataclass(frozen=True)
class CHeaderFacts:
    """Include spellings and external prototypes of one file's unmodified parse.

    ``digest`` is the SHA-256 of the bytes ``grammar`` parsed; header lookups
    reuse the facts only for a file whose current bytes have that digest.
    """

    grammar: str
    digest: bytes
    includes: tuple[str | None, ...]
    prototypes: frozenset[str]


@dataclass
class ObjCVisibility:
    """Source-order evidence for direct class messages within one translation unit."""

    imports: dict[str, int] = field(default_factory=dict)
    classes: dict[str, tuple[int, int]] = field(default_factory=dict)
    category_methods: set[str] = field(default_factory=set)
    ivars: set[tuple[str, str]] = field(default_factory=set)


@dataclass
class ParseState:
    references: dict[str, PendingReference] = field(default_factory=dict)
    objc_types: dict[str, ObjCTypeScope] = field(default_factory=dict)
    arguments: dict[str, dict[str, ArgumentScope]] = field(default_factory=dict)
    contract_hooks: dict[SourceLocation, list[ContractHook]] = field(default_factory=dict)
    resolved_type_files: set[str] = field(default_factory=set)
    conditional_type_targets: dict[tuple[str, str], str] = field(default_factory=dict)
    sql_triggers: list[SQLTrigger] = field(default_factory=list)
    sql_functions: dict[SourceLocation, SQLFunction] = field(default_factory=dict)
    call_sites: dict[str, CallSite] = field(default_factory=dict)
    java_record_block_ends: dict[SourceLocation, tuple[int, int]] = field(default_factory=dict)
    native_initializers: dict[SourceLocation, list[NativeInitializer]] = field(default_factory=dict)
    c_declarations: dict[str, CDeclarationIndex] = field(default_factory=dict)
    c_headers: dict[str, CHeaderFacts] = field(default_factory=dict)
    objc_visibility: dict[str, ObjCVisibility] = field(default_factory=dict)
    julia_main_markers: dict[SourceLocation, SourceLocation] = field(default_factory=dict)
    lua_loads: dict[SourceLocation, tuple[str, str | None]] = field(default_factory=dict)
    swift_implicit_initializers: set[str] = field(default_factory=set)
    go_shadowed_types: set[tuple[str, str, str]] = field(default_factory=set)

    def stage(self, edge: CodeEdge, reference: PendingReference) -> CodeEdge:
        key = str(next(_REFERENCE_IDS))
        self.references[key] = reference
        return replace(edge, attributes=(*edge.attributes, ("_lookup", key)))

    def reference(self, edge: CodeEdge) -> PendingReference | None:
        key = dict(edge.attributes).get("_lookup")
        return self.references.get(key) if isinstance(key, str) else None

    def merge(self, other: ParseState) -> None:
        self.references.update(other.references)
        self.objc_types.update(other.objc_types)
        for owner, scopes in other.arguments.items():
            self.arguments.setdefault(owner, {}).update(scopes)
        self.contract_hooks.update(other.contract_hooks)
        self.resolved_type_files.update(other.resolved_type_files)
        self.conditional_type_targets.update(other.conditional_type_targets)
        self.sql_triggers.extend(other.sql_triggers)
        self.sql_functions.update(other.sql_functions)
        self.call_sites.update(other.call_sites)
        self.java_record_block_ends.update(other.java_record_block_ends)
        self.native_initializers.update(other.native_initializers)
        self.c_declarations.update(other.c_declarations)
        self.c_headers.update(other.c_headers)
        self.objc_visibility.update(other.objc_visibility)
        self.julia_main_markers.update(other.julia_main_markers)
        self.lua_loads.update(other.lua_loads)
        self.swift_implicit_initializers.update(other.swift_implicit_initializers)
        self.go_shadowed_types.update(other.go_shadowed_types)

    def clear_references(self) -> None:
        self.references.clear()
        self.arguments.clear()
