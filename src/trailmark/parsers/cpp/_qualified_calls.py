"""Bounded C++ namespace lookup and macro qualification barriers."""

import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from tree_sitter import Node

from trailmark.models._parsing import CHeaderFacts
from trailmark.models._replace import replace
from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import Attribute, NodeKind
from trailmark.parsers._binding_index import syntax_nodes
from trailmark.parsers._c_headers import _directive_nodes, function_prototype_name, header_facts
from trailmark.parsers._common import node_text
from trailmark.parsers.c._macros import _conditional, _disabled_arm, _undef_name
from trailmark.parsers.c._recovery import _OPAQUE, _directive_text

_QUALIFIED = re.compile(r"(?:::)?[A-Za-z_]\w*(?:::[A-Za-z_]\w*)+")
_BARRIERS = frozenset(
    {
        "alias_declaration",
        "class_specifier",
        "struct_specifier",
        "declaration",
        "namespace_alias_definition",
        "type_definition",
        "type_parameter_declaration",
        "using_declaration",
    }
)


def _blocked_names(root: Node) -> set[str]:
    """Avoid guessing through aliases, using declarations and type parameters."""
    blocked = set()
    for node in syntax_nodes(root, _BARRIERS):
        if node.type == "declaration":
            for declarator in node.children_by_field_name("declarator"):
                prototype = function_prototype_name(declarator)
                if prototype:
                    blocked.add(prototype)
            continue
        name = node.child_by_field_name("name") or node.child_by_field_name("declarator")
        if name is not None:
            blocked.add(node_text(name))
        elif (
            node.type in {"using_declaration", "type_parameter_declaration"} and node.named_children
        ):
            blocked.add(node_text(node.named_children[-1]).rsplit("::", 1)[-1])
    return blocked


def bind_namespace_calls(graph: CodeGraph, root: Node, module: str) -> None:
    """Resolve only simple calls to a unique earlier definition in this file."""
    namespaces = {k for k, unit in graph.nodes.items() if unit.kind == NodeKind.NAMESPACE}
    if not namespaces:
        return
    blockers = _blocked_names(root)
    owners = {e.target_id: e.source_id for e in graph.edges if e.kind == EdgeKind.CONTAINS}
    inline = {
        (node.start_point.row + 1, node.start_point.column)
        for node in syntax_nodes(root, frozenset({"namespace_definition"}))
        if any(child.type == "inline" for child in node.children)
    }
    inline_namespaces = {
        key
        for key in namespaces
        if (loc := graph.nodes[key].location) and (loc.start_line, loc.start_col) in inline
    }
    competitors = set()
    functions: dict[tuple[str, str], list[str]] = {}
    for ident, unit in graph.nodes.items():
        owner = owners.get(ident, "")
        if owner in namespaces and unit.kind == NodeKind.FUNCTION:
            functions.setdefault((owner, unit.name), []).append(ident)
            while owner in inline_namespaces:
                owner = owners.get(owner, "")
                competitors.add((owner, unit.name))
    for index, edge in enumerate(graph.edges):
        raw = edge.target_id
        if (
            edge.kind != EdgeKind.CALLS
            or edge.location is None
            or not _QUALIFIED.fullmatch(raw)
            or dict(edge.attributes).get("binding_blocked")
        ):
            continue
        parts = raw.removeprefix("::").split("::")
        if blockers.intersection(parts):
            continue
        scope = module if raw.startswith("::") else owners.get(edge.source_id, "")
        seen: set[str] = set()
        while scope in graph.nodes and scope not in seen:
            seen.add(scope)
            prefix = scope + (":" if scope == module else ".")
            namespace = prefix + ".".join(parts[:-1])
            if namespace in namespaces:
                candidates = functions.get((namespace, parts[-1]), [])
                if len(candidates) == 1 and (namespace, parts[-1]) not in competitors:
                    target = graph.nodes[candidates[0]]
                    declared = target.location.start_line, target.location.start_col or 0
                    if declared <= (edge.location.start_line, edge.location.start_col or 0):
                        graph.edges[index] = replace(
                            edge,
                            target_id=target.id,
                            confidence=EdgeConfidence.INFERRED,
                            attributes=(*edge.attributes, ("cpp_qualified_name", raw)),
                        )
                break
            if prefix + parts[0] in graph.nodes:
                break
            scope = owners.get(scope, "")


@dataclass(frozen=True)
class _CppHeaderFacts(CHeaderFacts):
    """Source-ordered (line, action, spelling) records, local to a parse."""

    directives: tuple[tuple[int, str, str], ...]


def cpp_header_facts(source: bytes, root: Node) -> CHeaderFacts:
    """Keep macro visibility at each call, including changes after a quoted include."""
    facts = header_facts("cpp", source, root)
    directives = []
    conditions: dict[int, bool] = {}
    for node, include in zip(_directive_nodes(root), facts.includes, strict=True):
        if _inactive(node):
            continue
        line = node.start_point.row + 1
        if include:
            directives.append((line, "include", include))
        elif node.type == "preproc_call":
            undef = _undef_name(node)
            if undef and not _conditional(node, conditions):
                directives.append((line, "undef", undef))
        elif node.has_error and (
            wrapper := re.match(rb"\s*#\s*define\s+(\w+)\(", _directive_text(node.text or b""))
        ):
            # A comment inside a qualifier can displace the grammar's name field.
            directives.append((line, "wrapper", wrapper[1].decode()))
        elif (name := node.child_by_field_name("name")) is not None:
            action = "wrapper" if _changes_argument(node) else "define"
            directives.append((line, action, node_text(name)))
    return _CppHeaderFacts(
        facts.grammar, facts.digest, facts.includes, facts.prototypes, tuple(directives)
    )


def _inactive(node: Node) -> bool:
    while (parent := node.parent) is not None:
        if _disabled_arm(parent, node):
            return True
        node = parent
    return False


def _changes_argument(node: Node) -> bool:
    """Recognize single-argument macros that qualify, paste, discard or stringify."""
    params = node.child_by_field_name("parameters")
    if params is None or params.named_child_count != 1:
        return False
    value = node.child_by_field_name("value")
    parameter = re.escape(node_text(params.named_children[0]))
    body = _OPAQUE.sub(b" ", value.text or b"").decode() if value is not None else ""
    return (
        "#" in body
        or re.search(rf"\b{parameter}\b", body) is None
        or re.search(rf"::\s*{parameter}\b", body) is not None
    )


def wrapper_attributes(call: Node, *, qualified: bool) -> tuple[Attribute, ...]:
    if qualified and _inactive(call):
        return (("binding_blocked", True),)
    child = call
    while (args := child.parent) is not None and args.type == "parenthesized_expression":
        child = args
    if args is None or args.type != "argument_list":
        return ()
    if args.named_child_count > 1 and sum(n.type != "comment" for n in args.named_children) != 1:
        return ()
    outer = args.parent
    if outer is None or outer.type != "call_expression":
        return ()
    function = outer.child_by_field_name("function")
    if function is None or function.type != "identifier":
        return ()
    if not qualified and not node_text(function).isupper():
        return ()
    return (("cpp_call_wrapper", node_text(function)),)


def _active_directives(
    source: str,
    facts: _CppHeaderFacts,
    headers: dict[str, dict[Path, _CppHeaderFacts]],
) -> Iterator[tuple[int, str, str]]:
    """Fold selected direct headers into the caller at the point of inclusion."""
    for line, action, name in facts.directives:
        if action != "include":
            yield line, action, name
            continue
        path = Path(name)
        local = Path(os.path.normpath(Path(source).parent / path))
        candidates = headers.get(path.name, {})
        if local in candidates:
            matches = [candidates[local]]
        else:
            matches = [
                h for key, h in candidates.items() if key.parts[-len(path.parts) :] == path.parts
            ]
        for included in matches:
            for prototype in included.prototypes:
                yield line, "prototype", prototype
            for _, kind, spelling in included.directives:
                if kind != "include" and (kind != "undef" or len(matches) == 1):
                    yield line, kind, spelling


def guard_qualified_macros(graph: CodeGraph) -> None:
    """Revoke lookup when earlier directives could change the literal target."""
    headers: dict[str, dict[Path, _CppHeaderFacts]] = {}
    for path, facts in graph._parse_state.c_headers.items():
        if isinstance(facts, _CppHeaderFacts):
            headers.setdefault(Path(path).name, {})[Path(path)] = facts
    calls: dict[str, list[tuple[int, int]]] = {}
    for index, edge in enumerate(graph.edges):
        if edge.kind == EdgeKind.CALLS and edge.location is not None and edge.attributes:
            calls.setdefault(edge.location.file_path, []).append((edge.location.start_line, index))
    for source, sites in calls.items():
        facts = graph._parse_state.c_headers.get(source)
        if not isinstance(facts, _CppHeaderFacts) or not facts.directives:
            continue
        directives = _active_directives(source, facts, headers)
        current = next(directives, None)
        macros: set[str] = set()
        wrappers: set[str] = set()
        prototypes: set[str] = set()
        for line, index in sorted(sites):
            while current is not None and current[0] < line:
                _, action, name = current
                if action == "undef":
                    wrappers.discard(name)
                    macros.discard(name)
                elif action == "prototype":
                    prototypes.add(name)
                else:
                    macros.add(name)
                    if action == "wrapper":
                        wrappers.add(name)
                current = next(directives, None)
            edge = graph.edges[index]
            attrs = dict(edge.attributes)
            if attrs.get("binding_blocked"):
                continue
            raw = attrs.get("cpp_qualified_name")
            bare = attrs.get("bare_name")
            wrapper = attrs.get("cpp_call_wrapper")
            if isinstance(raw, str):
                parts = raw.split("::")
                if wrapper in wrappers or macros.intersection(parts) or parts[-1] in prototypes:
                    graph.edges[index] = _blocked(edge, raw)
            elif isinstance(bare, str) and wrapper in wrappers:
                graph.edges[index] = _blocked(edge, bare)
            elif isinstance(bare, str) and bare in wrappers:
                # Preserve per-file proxy identities for unbound macro invocations.
                target = bare if edge.target_id in graph.nodes else edge.target_id
                graph.edges[index] = _blocked(edge, target)


def _blocked(edge: CodeEdge, name: str) -> CodeEdge:
    return replace(
        edge,
        target_id=name,
        confidence=EdgeConfidence.UNCERTAIN,
        attributes=(*edge.attributes, ("binding_blocked", True)),
    )
