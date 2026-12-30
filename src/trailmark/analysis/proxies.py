"""Normalize unresolved graph references into explicit proxy nodes."""

from __future__ import annotations

import re
from array import array
from hashlib import sha256

from trailmark._source_context import source_path_key
from trailmark.analysis._error_handlers import _contains
from trailmark.models._replace import replace
from trailmark.models.constraints import CallSite
from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import TYPE_KINDS as _TYPE_KINDS
from trailmark.models.nodes import (
    Attribute,
    CodeUnit,
    NodeKind,
    NodeOrigin,
    SourceLocation,
    TypeRef,
)

_PROXY_MODULE = "proxy"
_PROXY_FILE = "<proxy>"


def ensure_proxy_nodes(graph: CodeGraph) -> CodeGraph:
    """Create concrete proxy nodes for unresolved references.

    The function mutates and returns ``graph`` so callers can normalize a graph
    before building indexes while preserving existing call sites.
    """
    _connect_deferred_calls(graph)
    _materialize_unresolved_calls(graph)
    materialize_type_use_edges(graph)
    return graph


def _connect_deferred_calls(graph: CodeGraph) -> None:
    """Expose nested callable bodies without claiming they execute eagerly."""
    nested = _deferred_callables(graph)
    if not nested:
        return
    existing = {
        (edge.source_id, edge.target_id) for edge in graph.edges if edge.kind == EdgeKind.CALLS
    }
    for owner, unit in nested:
        if (owner, unit.id) not in existing:
            graph.edges.append(
                CodeEdge(
                    owner,
                    unit.id,
                    EdgeKind.CALLS,
                    confidence=EdgeConfidence.UNCERTAIN,
                    location=unit.location,
                    attributes=(("deferred", True), *_guard_attributes(unit)),
                )
            )
            digest = graph.source_digests.get(unit.location.file_path)
            if digest is not None:
                graph.add_call_site(
                    CallSite(
                        owner,
                        graph.language,
                        unit.location,
                        digest,
                        "",
                        execution="deferred",
                        gaps=("deferred_execution",),
                        source_key=source_path_key(unit.location.file_path, graph.root_path),
                    )
                )


def _deferred_callables(graph: CodeGraph) -> list[tuple[str, CodeUnit]]:
    owners = {
        edge.target_id: edge.source_id for edge in graph.edges if edge.kind == EdgeKind.CONTAINS
    }
    callable_kinds = {NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.PROCEDURE}
    return [
        (owner, unit)
        for unit in graph.nodes.values()
        if unit.kind in callable_kinds
        and dict(unit.attributes).get("executable") is not False
        and ("cpp_unevaluated_creation", True) not in unit.attributes
        and (owner := _callable_owner(unit.id, graph, owners, callable_kinds)) is not None
        and dict(graph.nodes[owner].attributes).get("executable") is not False
    ]


def _callable_owner(
    node_id: str,
    graph: CodeGraph,
    owners: dict[str, str],
    callable_kinds: set[NodeKind],
) -> str | None:
    owner = owners.get(node_id)
    seen = set()
    while owner is not None and owner not in seen:
        seen.add(owner)
        container = graph.nodes.get(owner)
        if container is not None and container.kind in callable_kinds:
            return owner
        owner = owners.get(owner)
    return None


def _materialize_unresolved_calls(graph: CodeGraph) -> None:
    """Rewrite dangling call targets to proxy nodes so traversals retain them."""
    staged = CodeGraph(nodes=graph.nodes.copy(), root_path=graph.root_path)
    new_edges: list[CodeEdge] = []
    escaped = _DescendingProxyEscape(f"{_PROXY_MODULE}.unresolved:")
    settled: dict[str, str] = {}
    for edge in graph.edges:
        if edge.kind != EdgeKind.CALLS or _bound_call_target(graph, edge):
            new_edges.append(edge)
            continue

        proxy_id = settled.get(edge.target_id)
        if proxy_id is None:
            symbol = (
                _operator_symbol(edge.target_id) if graph.language == "haskell" else edge.target_id
            )
            proxy_id = escaped(symbol)
            existing = staged.nodes.get(proxy_id)
            if existing is not None and not _same_proxy_identity(
                existing, edge.target_id, "unresolved"
            ):
                digest = sha256(edge.target_id.encode("utf-8")).hexdigest()[:16]
                proxy_id = f"{proxy_id}__{digest}"
            _add_proxy_node(
                staged,
                proxy_id,
                edge.target_id,
                "unresolved",
                edge.location,
            )
            settled[edge.target_id] = proxy_id
        new_edges.append(
            replace(
                edge,
                target_id=proxy_id,
                attributes=edge.attributes + (("raw_target", edge.target_id),),
            )
        )

    graph.nodes.update(staged.nodes)
    graph.edges[:] = new_edges


def _bound_call_target(graph: CodeGraph, edge: CodeEdge) -> bool:
    target = graph.nodes.get(edge.target_id)
    if target is None:
        return False
    # A blocked lexical name can coincide with a module ID. Its spelling does
    # not establish a call to that module. Other frontends may retain a blocked
    # marker on calls whose local callable target has already been resolved.
    return target.kind != NodeKind.MODULE or not dict(edge.attributes).get("binding_blocked")


def _bound_type_names(graph: CodeGraph) -> dict[str, set[str]]:
    """Collect local parameters and those visible on directly enclosed methods."""
    bound = {
        unit.id: {p.name for p in unit.type_parameters}
        for unit in graph.nodes.values()
        if unit.type_parameters
    }
    if not bound:
        return bound
    for edge in graph.edges:
        if edge.kind != EdgeKind.CONTAINS or edge.source_id not in bound:
            continue
        owner = graph.nodes[edge.source_id]
        method = graph.nodes.get(edge.target_id)
        # Receiver-based containment, for example in Go, is not a lexical scope.
        if (
            owner.kind in _TYPE_KINDS
            and method is not None
            and method.kind == NodeKind.METHOD
            and _contains(owner.location, method.location)
        ):
            bound.setdefault(method.id, set()).update(bound[owner.id])
    return bound


def _guard_attributes(unit: CodeUnit) -> tuple[Attribute, ...]:
    """Late-created edges inherit the tests on their source occurrence."""
    return tuple(pair for pair in unit.attributes if pair[0] == "conditional_guards")


def materialize_type_use_edges(graph: CodeGraph) -> None:
    """Link type references before language-local candidate sets are merged.

    This pass can run independently of unresolved-call proxy creation. Existing
    type-use edges remain intact when normalization runs again after merging.
    """
    existing = {
        (edge.source_id, edge.target_id, edge.kind)
        for edge in graph.edges
        if edge.kind == EdgeKind.TYPE_USES
    }
    type_index = _type_index(graph)
    bound = _bound_type_names(graph)
    new_edges: list[CodeEdge] = []
    for unit in graph.nodes.values():
        attrs = dict(unit.attributes)
        if unit.location.file_path in graph._parse_state.resolved_type_files or attrs.get(
            "macro_template"
        ):
            continue
        scoped = attrs.get("rust_scoped_type_names")
        if isinstance(scoped, str):
            bound.setdefault(unit.id, set()).update(scoped.split())
        for type_ref in unit_type_refs(unit):
            if not type_ref.module and type_ref.name in bound.get(unit.id, ()):
                continue
            # Same-arm targets were resolved while the physical directive
            # boundaries were still available. A bare name can select a decoy.
            target_id = None
            if not type_ref.module and graph._parse_state.conditional_type_targets:
                target_id = graph._parse_state.conditional_type_targets.get(
                    (unit.id, type_ref.name)
                )
            if target_id is None:
                target_id = _resolve_type_ref(type_ref, type_index, unit.id)
            if target_id is None:
                continue
            key = (unit.id, target_id, EdgeKind.TYPE_USES)
            if key in existing:
                continue
            existing.add(key)
            new_edges.append(
                CodeEdge(
                    source_id=unit.id,
                    target_id=target_id,
                    kind=EdgeKind.TYPE_USES,
                    attributes=(("type_name", type_ref.name), *_guard_attributes(unit)),
                )
            )
    graph.edges.extend(new_edges)


def _add_proxy_node(
    graph: CodeGraph,
    proxy_id: str,
    raw_symbol: str,
    proxy_kind: str,
    location: SourceLocation | None,
) -> None:
    """Insert or reuse the same proxy identity; reject namespace/escaping collisions."""
    existing = graph.nodes.get(proxy_id)
    if existing is not None:
        if not _same_proxy_identity(existing, raw_symbol, proxy_kind):
            raise ValueError(f"Proxy identities collide at node ID {proxy_id!r}: {raw_symbol!r}")
        return

    graph.nodes[proxy_id] = CodeUnit(
        id=proxy_id,
        name=raw_symbol,
        kind=NodeKind.PROXY,
        location=location or _proxy_location(graph),
        origin=NodeOrigin.PROXY,
        attributes=(
            ("raw_symbol", raw_symbol),
            ("proxy_kind", proxy_kind),
        ),
    )


def _same_proxy_identity(node: CodeUnit, raw_symbol: str, proxy_kind: str) -> bool:
    attributes = dict(node.attributes)
    return (
        node.origin == NodeOrigin.PROXY
        and node.kind == NodeKind.PROXY
        and node.name == raw_symbol
        and attributes.get("raw_symbol") == raw_symbol
        and attributes.get("proxy_kind") == proxy_kind
    )


def _proxy_location(graph: CodeGraph) -> SourceLocation:
    file_path = graph.root_path or _PROXY_FILE
    return SourceLocation(file_path=file_path, start_line=0, end_line=0)


def _proxy_id(kind: str, raw_symbol: str) -> str:
    return f"{_PROXY_MODULE}.{kind}:{_escape_proxy_symbol(raw_symbol)}"


_SYMBOL_BYTES = frozenset(b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_.@$:-")
_SYMBOL_CHARS = frozenset(map(chr, _SYMBOL_BYTES))
# Map every byte outside the symbol alphabet to a space, the separator of bytes.split().
_SYMBOL_SPACES = bytes(byte if byte in _SYMBOL_BYTES else 32 for byte in range(256))


class _DescendingProxyEscape:
    """Reuse escaped prefixes when call targets arrive longest first."""

    def __init__(self, prefix: str = "") -> None:
        self.prefix = prefix
        self.raw = ""
        self.escaped = ""
        self.prefix_lengths: array[int] | None = None
        self.descending = 0

    def __call__(self, raw: str) -> str:
        if raw and raw == self.raw:
            return self.escaped
        if len(raw) >= 1024 and self.raw.startswith(raw):
            self.descending += 1
            if self.descending >= 3:
                if self.prefix_lengths is None:
                    self.prefix_lengths = _escaped_prefix_lengths(self.raw)
                length = self.prefix_lengths[len(raw)]
                if length:
                    return self.escaped[: len(self.prefix) + length]
        else:
            self.descending = 0
        self.raw = raw
        self.escaped = self.prefix + _escape_proxy_symbol(raw)
        self.prefix_lengths = None
        return self.escaped


def _escaped_prefix_lengths(raw: str) -> array[int]:
    """Map raw prefix lengths to their escaped lengths, excluding trailing whitespace."""
    lengths = array("I", [0])
    size = 0
    seen = False
    pending_space = False
    in_bad_run = False
    for char in raw:
        if char.isspace():
            if seen:
                pending_space = True
            in_bad_run = False
        else:
            if pending_space:
                size += 1
                pending_space = False
            seen = True
            if char in _SYMBOL_CHARS:
                size += 1
                in_bad_run = False
            elif not in_bad_run:
                size += 1
                in_bad_run = True
        lengths.append(size)
    return lengths


def _escape_proxy_symbol(raw_symbol: str) -> str:
    """Replace each whitespace run, then each run outside the symbol alphabet, with ``_``.

    Unresolved C++ call targets can be whole chained expressions, so their
    total length grows quadratically with chain length. Regex substitution
    with a match every few characters is slow, so this uses C-level
    split/join, which collapse runs the same way: ``str.split()`` splits on
    exactly the characters ``\\s`` matches, and the stripped text has no
    leading or trailing whitespace. Non-ASCII text keeps the regex.
    """
    text = raw_symbol.strip() or "unknown"
    text = "_".join(text.split())
    if not text.isascii():
        return re.sub(r"[^0-9A-Za-z_.@$:-]+", "_", text)
    mapped = text.encode("ascii").translate(_SYMBOL_SPACES)
    words = mapped.split()
    if not words:
        return "_"
    escaped = b"_".join(words)
    if mapped[0] == 32:
        escaped = b"_" + escaped
    if mapped[-1] == 32:
        escaped += b"_"
    return escaped.decode("ascii")


def _type_index(graph: CodeGraph) -> dict[str, str | None]:
    index: dict[str, str | None] = {}
    for node_id, node in graph.nodes.items():
        if node.kind not in _TYPE_KINDS:
            continue
        # Objective-C protocols occupy a separate namespace from bare class types.
        attrs = dict(node.attributes)
        if attrs.get("macro_template") or attrs.get("objc_protocol"):
            continue
        for key in {
            node_id,
            node_id.replace(":", ".", 1),
            node.name,
            node_id.rsplit(":", 1)[-1],
            node_id.rsplit(".", 1)[-1],
        }:
            existing = index.get(key)
            if existing is None and key in index:
                continue
            if key in index and existing != node_id:
                index[key] = None
            else:
                index[key] = node_id
    return index


def _resolve_type_ref(
    type_ref: TypeRef,
    type_index: dict[str, str | None],
    owner_id: str = "",
) -> str | None:
    candidates = [type_ref.name]
    if owner_id and not type_ref.module:
        module, _, path = owner_id.partition(":")
        parts = path.split(".")
        local = [
            f"{module}:{'.'.join(parts[:depth])}.{type_ref.name}"
            for depth in range(len(parts), 0, -1)
        ]
        candidates = local + [f"{module}:{type_ref.name}"] + candidates
    if type_ref.module:
        candidates.insert(0, f"{type_ref.module}.{type_ref.name}")
        candidates.insert(0, f"{type_ref.module}:{type_ref.name}")
    for candidate in candidates:
        target_id = type_index.get(candidate)
        if target_id is not None:
            return target_id
    return None


def unit_type_refs(unit: CodeUnit) -> list[TypeRef]:
    """Return parameter, return, exception and generic-bound type references.

    Generic arguments are flattened after their containing reference. Exception
    event hints already present in the list are not repeated.
    """
    declared = [param.type_ref for param in unit.parameters if param.type_ref is not None]
    if unit.return_type is not None:
        declared.append(unit.return_type)
    declared.extend(unit.exception_types)
    refs = [item for ref in declared for item in _flatten_type_ref(ref)]
    for event in unit.exception_events:
        for ref in event.types:
            refs.extend(item for item in _flatten_type_ref(ref) if item not in refs)
    for type_param in unit.type_parameters:
        defaults = [type_param.default] if type_param.default is not None else []
        bounds = [*type_param.constraints, *defaults]
        refs.extend(item for bound in bounds for item in _flatten_type_ref(bound))
    return refs


def _flatten_type_ref(type_ref: TypeRef) -> list[TypeRef]:
    refs = [type_ref]
    for arg in type_ref.generic_args:
        refs.extend(_flatten_type_ref(arg))
    return refs


def _operator_symbol(raw: str) -> str:
    names = {
        "+": "plus",
        "-": "minus",
        "*": "times",
        "/": "slash",
        "$": "apply",
        ".": "compose",
        "=": "equal",
        "<": "less",
        ">": "greater",
        "!": "bang",
        "&": "and",
        "|": "or",
        ":": "cons",
        "^": "caret",
        "%": "percent",
    }
    module, _, name = raw.partition(":")
    if name and all(not char.isalnum() and char not in "_'" for char in name):
        return f"{module}:$operator.{'_'.join(names.get(char, f'u{ord(char):x}') for char in name)}"
    return raw
