"""Direct Ruby singleton calls through literal relative requires."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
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

_CONSTANT_CALL = re.compile(r"((?:::)?[A-Z]\w*(?:::[A-Z]\w*)*)\.([a-zA-Z_]\w*[?!]?)")


class RelativeRequires:
    """Keep file-local loading and constant evidence until directory linking."""

    def __init__(self) -> None:
        self.loaded: dict[str, set[str]] = defaultdict(set)
        self.assigned: dict[str, set[str]] = defaultdict(set)
        self.unsafe: set[str] = set()

    def record(self, root: Node, path: str, module: str, graph: CodeGraph) -> None:
        if root.has_error:
            self.unsafe.add(module)
            return
        for node in syntax_nodes(
            root,
            frozenset({"assignment", "operator_assignment", "method", "singleton_method", "call"}),
        ):
            left = node.child_by_field_name("left")
            if left is not None and left.type in {"constant", "scope_resolution"}:
                self.assigned[module].add(node_text(left).split("::")[-1])
            receiver = node.child_by_field_name("object")
            if receiver is not None and receiver.type != "self":
                self.unsafe.add(module)
            name = node.child_by_field_name("name")
            if name is not None and node_text(name) == "require_relative":
                self.unsafe.add(module)
                return
            method = node.child_by_field_name("method")
            if method is not None and node_text(method) in {
                "const_set",
                "remove_const",
                "define_singleton_method",
                "private_class_method",
                "remove_method",
                "undef_method",
            }:
                self.unsafe.add(module)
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

    def link(self, graph: CodeGraph) -> None:
        link_cross_file_calls(graph)
        if not self.loaded:
            return
        owners = {e.target_id: e.source_id for e in graph.edges if e.kind == EdgeKind.CONTAINS}
        counts = Counter(e.target_id for e in graph.edges if e.kind == EdgeKind.CONTAINS)
        aliases = alias_index(graph)
        constants: dict[str, list[str]] = defaultdict(list)
        for unit in graph.nodes.values():
            if unit.kind in {NodeKind.CLASS, NodeKind.MODULE} and unit.id in owners:
                constants[unit.id.partition(":")[2].replace("::", ".")].append(unit.id)
        for index, edge in enumerate(graph.edges):
            if edge.kind != EdgeKind.CALLS or edge.target_id in graph.nodes:
                continue
            module = edge.source_id.partition(":")[0]
            match = _CONSTANT_CALL.fullmatch(edge.target_id)
            if (
                module not in self.loaded
                or match is None
                or module in self.unsafe
                or dict(edge.attributes).get("binding_blocked")
            ):
                continue
            raw, method = match.groups()
            receiver = raw.removeprefix("::").replace("::", ".")
            if self.assigned[module].intersection(receiver.split(".")):
                continue
            # Ruby searches lexically enclosing constants before the root. A
            # nearer declaration hides outer candidates even if it has no method.
            scope = module if raw.startswith("::") else owners.get(edge.source_id, module)
            while scope != module:
                prefix = scope.partition(":")[2].replace("::", ".")
                if f"{prefix}.{receiver.split('.')[0]}" in constants:
                    receiver = f"{prefix}.{receiver}"
                    break
                scope = owners.get(scope, module)
            candidates = constants.get(receiver, [])
            if len(candidates) != 1:
                continue
            owner = candidates[0]
            provider = owner.partition(":")[0]
            target = f"{owner}.self.{method}"
            if (
                provider in self.loaded[module]
                and provider not in self.unsafe
                and not self.assigned[provider].intersection(receiver.split("."))
                and counts[owner] == counts[target] == 1
                and (owner, method, "singleton") not in aliases
                and dict(graph.nodes[target].attributes).get("ruby_visibility") == "public"
            ):
                graph.edges[index] = replace(
                    edge, target_id=target, confidence=EdgeConfidence.INFERRED
                )
