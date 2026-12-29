"""Direct Ruby singleton calls in one file or through literal relative requires."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

from tree_sitter import Node

from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind
from trailmark.parsers._binding_index import syntax_nodes
from trailmark.parsers._common import (
    link_cross_file_calls,
    make_location,
    node_text,
    planned_source,
)
from trailmark.parsers.ruby._aliases import alias_index
from trailmark.parsers.ruby._visibility import (
    CLASS_VISIBILITIES,
    VISIBILITIES,
    visibility_modifier,
    visibility_names,
)

_CONSTANT_CALL = re.compile(r"((?:::)?[A-Z]\w*(?:::[A-Z]\w*)*)\.([a-zA-Z_]\w*[?!]?)")
_CHANGES = frozenset(
    {
        "const_set",
        "remove_const",
        "define_singleton_method",
        "remove_method",
        "undef_method",
    }
)


def _lexical_name(item: Node, name: str = "") -> str:
    parent = item.parent
    while parent is not None and not name.startswith("::"):
        if parent.type in {"class", "module"} and (owner := parent.child_by_field_name("name")):
            name = f"{node_text(owner)}::{name}" if name else node_text(owner)
        parent = parent.parent
    return name.removeprefix("::").replace("::", ".")


def _assigned_constants(left: Node) -> Iterator[str]:
    """Only inspect targets of parallel assignment, never the right-hand values."""
    pending = [left]
    while pending:
        item = pending.pop()
        if item.type in {"left_assignment_list", "destructured_left_assignment", "rest_assignment"}:
            pending.extend(item.named_children)
        elif item.type in {"constant", "scope_resolution"}:
            name = node_text(item)
            yield _lexical_name(item, name.removeprefix("self::"))
            if item.type == "scope_resolution" and not name.startswith("self::"):
                # The namespace might have been looked up from the root.
                root = name.removeprefix("::").replace("::", ".")
                yield root.removeprefix("Object.")


def _body_owner(node: Node) -> str:
    """Direct class body statement, including inline visibility declarations."""
    body = node.parent
    if body is not None and body.type == "argument_list":
        call = body.parent
        if call is not None and visibility_modifier(call):
            body = call.parent
    if body is not None and body.type == "body_statement" and body.parent is not None:
        return body.parent.type
    return ""


def _inside_singleton(node: Node) -> bool:
    parent = node.parent
    while parent is not None:
        if parent.type in {"class", "module", "singleton_class"}:
            return parent.type == "singleton_class"
        parent = parent.parent
    return False


def _untracked_visibility(call: Node, name: str) -> bool:
    """The parser applies literal modifiers directly inside a class body."""
    owner = _body_owner(call)
    modifier = visibility_modifier(call)
    if name in VISIBILITIES and (owner in {"class", "module"} or not modifier):
        return False
    return (
        owner not in {"class", "module", "singleton_class"}
        or not modifier
        or visibility_names(call) is None
    )


class RelativeRequires:
    """Keep file-local loading and constant evidence until directory linking."""

    def __init__(self) -> None:
        self.loaded: dict[str, set[str]] = defaultdict(set)
        self.assigned: dict[str, set[str]] = defaultdict(set)
        self.unsafe: set[str] = set()
        self.unknown_bases: set[str] = set()

    def record(self, root: Node, path: str, module: str, graph: CodeGraph) -> None:
        if root.has_error:
            self.unsafe.add(module)
            return
        for node in syntax_nodes(
            root,
            frozenset(
                {
                    "assignment",
                    "operator_assignment",
                    "method",
                    "singleton_method",
                    "singleton_class",
                    "superclass",
                    "call",
                    "undef",
                }
            ),
        ):
            name = node.child_by_field_name("name")
            if name is not None and node_text(name) == "require_relative":
                self.unsafe.add(module)
                return
            self._record_change(module, node)
        for node in root.named_children:
            if node.type != "call" or node.child_by_field_name("receiver") is not None:
                continue
            method = node.child_by_field_name("method")
            args = node.child_by_field_name("arguments")
            if (
                method is None
                or node_text(method) != "require_relative"
                or args is None
                or len(args.named_children) != 1
            ):
                continue
            literal = args.named_children[0]
            if literal.type != "string" or any(
                c.type != "string_content" for c in literal.named_children
            ):
                continue
            name = "".join(node_text(c) for c in literal.named_children)
            if not name or Path(name).is_absolute():
                continue
            source = planned_source(
                str(Path(path).parent / (name if name.endswith(".rb") else name + ".rb"))
            )
            if source is not None and source[1] == "ruby":
                self.loaded[module].add(source[0])
                graph.edges.append(
                    CodeEdge(
                        module, source[0], EdgeKind.IMPORTS, location=make_location(node, path)
                    )
                )

    def _record_change(self, module: str, node: Node) -> None:
        """Keep unmodeled overrides and indirect changes from proving a target."""
        if node.type in {"assignment", "operator_assignment"}:
            left = node.child_by_field_name("left")
            if left is not None:
                for constant in _assigned_constants(left):
                    self.assigned[module].add(constant)
        elif node.type in {"singleton_class", "singleton_method"}:
            receiver = node.child_by_field_name(
                "value" if node.type == "singleton_class" else "object"
            )
            if (
                receiver is None
                or receiver.type != "self"
                or _body_owner(node) not in {"class", "module"}
            ):
                self.unsafe.add(module)
        elif node.type == "superclass":
            if not any(c.type in {"constant", "scope_resolution"} for c in node.named_children):
                self.unknown_bases.add(f"{module}:{_lexical_name(node)}")
        elif node.type == "call":
            method = node.child_by_field_name("method")
            operation = node_text(method) if method is not None else ""
            if operation in {"include", "prepend"}:
                self.unknown_bases.add(f"{module}:{_lexical_name(node)}")
            elif _untracked_change(node, operation):
                self.unsafe.add(module)
        elif (node.type == "undef" or _body_owner(node) != "singleton_class") and _inside_singleton(
            node
        ):
            self.unsafe.add(module)

    def link(self, graph: CodeGraph) -> None:
        link_cross_file_calls(graph)
        self.link_singletons(graph)

    def _assignments(self, module: str) -> set[str] | None:
        """A nested load can invalidate a binding without granting new targets."""
        if not self.assigned and not self.unsafe:
            return set()
        pending = [module]
        seen: set[str] = set()
        assigned: set[str] = set()
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            if current in self.unsafe:
                return None
            seen.add(current)
            assigned.update(self.assigned.get(current, ()))
            pending.extend(self.loaded.get(current, ()))
        return assigned

    def link_singletons(self, graph: CodeGraph) -> None:
        """Bind calls only after all local and directly required declarations are known."""
        calls = [
            (i, match.groups())
            for i, edge in enumerate(graph.edges)
            if edge.kind == EdgeKind.CALLS
            and edge.target_id not in graph.nodes
            and (match := _CONSTANT_CALL.fullmatch(edge.target_id))
            and not dict(edge.attributes).get("binding_blocked")
        ]
        if not calls:
            return
        index = _Constants(graph, self.unknown_bases)
        aliases = alias_index(graph)
        effects: dict[str, set[str] | None] = {}
        for i, (raw, method) in calls:
            edge = graph.edges[i]
            module = edge.source_id.partition(":")[0]
            if module not in effects:
                effects[module] = self._assignments(module)
            assigned = effects[module]
            if assigned is None:
                continue
            owner = index.resolve(edge.source_id, raw, assigned, self.loaded[module])
            if owner is None:
                continue
            target = f"{owner}.self.{method}"
            if (
                index.counts[target] == 1
                and (owner, method, "singleton") not in aliases
                and dict(graph.nodes[target].attributes).get("ruby_visibility") == "public"
            ):
                graph.edges[i] = replace(edge, target_id=target, confidence=EdgeConfidence.INFERRED)


class _Constants:
    """Resolve a constant receiver before looking for its singleton method."""

    def __init__(self, graph: CodeGraph, unknown_bases: set[str]) -> None:
        self.unknown_bases = unknown_bases
        self.owners = {e.target_id: e.source_id for e in graph.edges if e.kind == EdgeKind.CONTAINS}
        self.counts = Counter(e.target_id for e in graph.edges if e.kind == EdgeKind.CONTAINS)
        self.bases: dict[str, list[str]] = defaultdict(list)
        self.names: dict[str, list[str]] = defaultdict(list)
        for edge in graph.edges:
            if edge.kind == EdgeKind.INHERITS:
                self.bases[edge.source_id].append(edge.target_id)
        for unit in graph.nodes.values():
            if unit.kind in {NodeKind.CLASS, NodeKind.MODULE} and unit.id in self.owners:
                self.names[_qualified(unit.id)].append(unit.id)

    def resolve(self, source: str, raw: str, assigned: set[str], imports: set[str]) -> str | None:
        module = source.partition(":")[0]
        receiver = raw.removeprefix("::").replace("::", ".")
        if not raw.startswith("::"):
            head = receiver.partition(".")[0]
            for scope in self._scopes(source, module, imports, assigned):
                if scope is None:
                    return None
                prefix = _qualified(scope)
                if f"{prefix}.{head}" in self.names or f"{prefix}.{head}" in assigned:
                    receiver = f"{prefix}.{receiver}"
                    break
        prefix = receiver
        while prefix:
            if prefix in assigned:
                return None
            prefix = prefix.rpartition(".")[0]
        candidates = self.names.get(receiver, [])
        if len(candidates) != 1:
            return None
        owner = candidates[0]
        provider = owner.partition(":")[0]
        if self.counts[owner] != 1 or (provider != module and provider not in imports):
            return None
        return owner

    def _scopes(
        self, source: str, module: str, imports: set[str], assigned: set[str]
    ) -> Iterator[str | None]:
        """Lexical scopes precede the innermost class's ancestors and then the root."""
        yield from self._lexical(source)
        scope = self.owners.get(source, module)
        seen = set()
        while scope in self.bases or scope in self.unknown_bases:
            parents = self.bases[scope]
            if scope in self.unknown_bases or len(parents) != 1 or scope in seen:
                yield None
                return
            seen.add(scope)
            base = parents[0]
            name = _qualified(base)
            provider = base.partition(":")[0]
            if (
                self.counts[base] != 1
                or len(self.names[name]) != 1
                or name in assigned
                or any(f"{_qualified(p)}.{name}" in assigned for p in self._lexical(scope))
                or (provider != module and provider not in imports)
            ):
                yield None  # An uninspected base might shadow a root constant.
                return
            scope = base
            yield scope

    def _lexical(self, source: str) -> Iterator[str]:
        while source in self.owners:
            source = self.owners[source]
            if source in self.owners:
                yield source


def _qualified(unit_id: str) -> str:
    return unit_id.partition(":")[2].replace("::", ".")


def _untracked_change(call: Node, name: str) -> bool:
    if name in CLASS_VISIBILITIES or name in VISIBILITIES:
        return _untracked_visibility(call, name)
    if name == "require_relative":
        return call.parent is None or call.parent.type != "program"
    if name == "define_method":
        return _inside_singleton(call) or call.child_by_field_name("receiver") is not None
    return name in _CHANGES
