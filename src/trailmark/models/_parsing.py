"""Private lookup state carried through source-graph merges, never exported."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from itertools import count

from trailmark.models.constraints import CallSite
from trailmark.models.edges import CodeEdge
from trailmark.models.nodes import SourceLocation

_REFERENCE_IDS = count()


@dataclass(frozen=True)
class Lookup:
    tiers: tuple[tuple[str, ...], ...]
    position: tuple[int, int] = (0, 0)
    atomic: bool = False
    group: str | None = None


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
class ParseState:
    references: dict[str, PendingReference] = field(default_factory=dict)
    arguments: dict[str, dict[str, ArgumentScope]] = field(default_factory=dict)
    resolved_type_files: set[str] = field(default_factory=set)
    sql_triggers: list[SQLTrigger] = field(default_factory=list)
    sql_functions: dict[SourceLocation, SQLFunction] = field(default_factory=dict)
    call_sites: dict[str, CallSite] = field(default_factory=dict)
    c_declarations: dict[str, CDeclarationIndex] = field(default_factory=dict)
    c_headers: dict[str, CHeaderFacts] = field(default_factory=dict)
    swift_implicit_initializers: set[str] = field(default_factory=set)

    def stage(self, edge: CodeEdge, reference: PendingReference) -> CodeEdge:
        key = str(next(_REFERENCE_IDS))
        self.references[key] = reference
        return replace(edge, attributes=(*edge.attributes, ("_lookup", key)))

    def reference(self, edge: CodeEdge) -> PendingReference | None:
        key = dict(edge.attributes).get("_lookup")
        return self.references.get(key) if isinstance(key, str) else None

    def merge(self, other: ParseState) -> None:
        self.references.update(other.references)
        for owner, scopes in other.arguments.items():
            self.arguments.setdefault(owner, {}).update(scopes)
        self.resolved_type_files.update(other.resolved_type_files)
        self.sql_triggers.extend(other.sql_triggers)
        self.sql_functions.update(other.sql_functions)
        self.call_sites.update(other.call_sites)
        self.c_declarations.update(other.c_declarations)
        self.c_headers.update(other.c_headers)
        self.swift_implicit_initializers.update(other.swift_implicit_initializers)

    def clear_references(self) -> None:
        self.references.clear()
        self.arguments.clear()
