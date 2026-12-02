"""Retain conditional C-family callables and their syntactic owner alternatives."""

from __future__ import annotations

import json
from bisect import bisect_right
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

from tree_sitter import Node, Parser, Range, Tree

from trailmark.models._replace import replace
from trailmark.models.constraints import CallSite
from trailmark.models.diagnostics import ParseDiagnostic
from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind
from trailmark.parsers._binding_index import query_nodes
from trailmark.parsers._c_conditional_profiles import (
    CONDITIONAL,
    Directive,
    SourceProfile,
    condition,
    profile_views,
)
from trailmark.parsers._common import make_location

_FUNCTIONS = frozenset(
    {"function_definition", "method_definition", "lambda_expression", "block_literal"}
)
_OWNERS = frozenset(
    {
        "namespace_definition",
        "class_specifier",
        "struct_specifier",
        "class_implementation",
        "category_implementation",
        "function_definition",
        "method_definition",
    }
)
type ParseView = Callable[[Tree, bytes], tuple[CodeGraph, Tree]]

if TYPE_CHECKING:
    from trailmark.parsers.cpp._block_macros import _Token


def _conditional_tokens(tokens: Sequence[_Token]) -> list[Directive]:
    from trailmark.parsers.c._recovery import _directive_text

    result = []
    for token in tokens:
        text = _directive_text(token.text)
        match = CONDITIONAL.match(text)
        if match is not None:
            kind = match[1]
            predicate = condition(text, kind)
            result.append((token.start, token.end, kind, predicate))
    return result


def _brace_groups(tokens: Sequence[_Token]) -> list[tuple[int, int]] | None:
    from trailmark.parsers.c._recovery import _directive_text

    stack: list[tuple[int, int, int, bool]] = []
    groups = []
    for token in tokens:
        match = CONDITIONAL.match(_directive_text(token.text))
        if match is not None:
            kind = match[1]
            if kind in {b"if", b"ifdef", b"ifndef"}:
                stack.append((token.start, 0, 0, False))
            elif not stack:
                return None
            else:
                start, depth, minimum, changed = stack.pop()
                changed |= depth != 0 or minimum < 0
                if kind == b"endif":
                    if changed:
                        groups.append((start, token.end))
                else:
                    stack.append((start, 0, 0, changed))
        elif token.text in {b"{", b"}"}:
            delta = 1 if token.text == b"{" else -1
            stack = [(s, d + delta, min(m, d + delta), c) for s, d, m, c in stack]
    return None if stack else groups


def _profile_tree(parser: Parser, source: bytes, profile: SourceProfile) -> Tree:
    starts = [0, *(index + 1 for index, byte in enumerate(source) if byte == 10)]

    def point(offset: int) -> tuple[int, int]:
        row = bisect_right(starts, offset) - 1
        return row, offset - starts[row]

    ranges = []
    left = 0
    for start, end in profile.excluded:
        if left < start:
            ranges.append(Range(point(left), point(start), left, start))
        left = max(left, end)
    if left < len(source):
        ranges.append(Range(point(left), point(len(source)), left, len(source)))
    bounded = Parser(parser.language)
    bounded.included_ranges = ranges
    return bounded.parse(profile.source)


def _error_count(tree: Tree) -> int:
    pending, count = [tree.root_node], 0
    while pending:
        node = pending.pop()
        count += node.is_error or node.is_missing
        pending.extend(node.children)
    return count


def _intersects(node: Node, groups: Sequence[tuple[int, int]]) -> bool:
    return any(node.start_byte < end and start < node.end_byte for start, end in groups)


def _affected(node: Node, groups: Sequence[tuple[int, int]]) -> Node | None:
    ancestor: Node | None = node
    while ancestor is not None:
        if ancestor.type in _FUNCTIONS and _intersects(ancestor, groups):
            return ancestor
        if ancestor.type in _OWNERS and any(
            ancestor.start_byte in range(start, end) for start, end in groups
        ):
            return ancestor
        ancestor = ancestor.parent
    return None


def _affected_ids(graph: CodeGraph, tree: Tree, groups: Sequence[tuple[int, int]]) -> set[str]:
    locations = {
        make_location(node, graph.root_path)
        for node in query_nodes(tree.root_node, None, _FUNCTIONS)
        if not node.has_error and _affected(node, groups) is not None
    }
    return {
        key
        for key, unit in graph.nodes.items()
        if unit.kind in {NodeKind.FUNCTION, NodeKind.METHOD} and unit.location in locations
    }


def _mark(graph: CodeGraph, affected: set[str], profile: str) -> None:
    for key in affected:
        unit = graph.nodes[key]
        attrs = dict(unit.attributes)
        attrs.update(conditional_source=True, parse_incomplete=True, syntax_recovered=True)
        graph.nodes[key] = replace(unit, attributes=tuple(attrs.items()))
    graph.edges[:] = [
        replace(
            edge,
            confidence=EdgeConfidence.UNCERTAIN,
            attributes=(*edge.attributes, ("conditional_profiles", json.dumps([profile]))),
        )
        if edge.source_id in affected and edge.kind in {EdgeKind.CALLS, EdgeKind.REFERENCES}
        else edge
        for edge in graph.edges
    ]
    for sites in (graph.call_sites, graph._parse_state.call_sites):
        for key, site in sites.items():
            if site.caller_id in affected:
                sites[key] = replace(site, gaps=tuple(sorted({*site.gaps, "conditional_source"})))


def _ancestors(graph: CodeGraph, seeds: set[str]) -> set[str]:
    adjacent: dict[str, set[str]] = {}
    for edge in graph.edges:
        if edge.kind == EdgeKind.CONTAINS:
            adjacent.setdefault(edge.target_id, set()).add(edge.source_id)
    keep, pending = set(seeds), list(seeds)
    while pending:
        for key in adjacent.get(pending.pop(), ()):
            if key not in keep:
                keep.add(key)
                pending.append(key)
    return keep


def _profile_names(graph: CodeGraph, incoming: CodeGraph, keep: set[str]) -> dict[str, str]:
    renamed = {}
    for key in sorted(keep):
        unit, previous = incoming.nodes.get(key), graph.nodes.get(key)
        if (
            unit is not None
            and previous is not None
            and unit.location != previous.location
            and unit.kind in {NodeKind.FUNCTION, NodeKind.METHOD}
        ):
            renamed[key] = f"{key}@{unit.location.start_line}_{unit.location.start_col or 0}"
    return _owned_names(keep, renamed)


def _owned_names(keep: set[str], renamed: dict[str, str]) -> dict[str, str]:
    for key in sorted(keep, key=lambda value: value.count(".")):
        parent = key.rpartition(".")[0]
        while parent:
            if parent in renamed:
                renamed[key] = renamed[parent] + renamed.get(key, key)[len(parent) :]
                break
            parent = parent.rpartition(".")[0]
    return renamed


def _merge_profile(graph: CodeGraph, incoming: CodeGraph, affected: set[str]) -> None:
    bodies = affected
    edges = [
        edge
        for edge in incoming.edges
        if edge.source_id in bodies and edge.kind != EdgeKind.CONTAINS
    ]
    keep = _ancestors(incoming, bodies | {edge.target_id for edge in edges})
    renamed = _profile_names(graph, incoming, keep)
    for key in keep:
        if key in incoming.nodes:
            unit = incoming.nodes[key]
            ident = renamed.get(key, key)
            graph.nodes.setdefault(ident, replace(unit, id=ident))
    edges.extend(
        edge for edge in incoming.edges if edge.kind == EdgeKind.CONTAINS and edge.target_id in keep
    )
    graph.edges.extend(
        replace(
            edge,
            source_id=renamed.get(edge.source_id, edge.source_id),
            target_id=renamed.get(edge.target_id, edge.target_id),
        )
        for edge in edges
    )
    _merge_sites(graph.call_sites, incoming.call_sites, bodies, renamed)
    _merge_sites(graph._parse_state.call_sites, incoming._parse_state.call_sites, bodies, renamed)
    graph._parse_state.references.update(incoming._parse_state.references)
    graph._parse_state.arguments.update(incoming._parse_state.arguments)


def _merge_sites(
    current: dict[str, CallSite],
    incoming: dict[str, CallSite],
    bodies: set[str],
    renamed: dict[str, str],
) -> None:
    for site in incoming.values():
        if site.caller_id in bodies:
            site = replace(site, caller_id=renamed.get(site.caller_id, site.caller_id))
            previous = current.get(site.id)
            if previous is not None and previous != site:
                site = replace(
                    site,
                    arguments=(),
                    receiver=None,
                    execution="unknown",
                    gaps=tuple(
                        sorted({*site.gaps, *previous.gaps, "conditional_operands_unknown"})
                    ),
                )
            current[site.id] = site


def mark_conditional_calls(graph: CodeGraph) -> None:
    """Keep conditional call evidence uncertain after directory linking."""
    conditional = {
        key for key, unit in graph.nodes.items() if dict(unit.attributes).get("conditional_source")
    }
    graph.edges[:] = [
        replace(edge, confidence=EdgeConfidence.UNCERTAIN)
        if edge.kind in {EdgeKind.CALLS, EdgeKind.REFERENCES}
        and (
            edge.source_id in conditional
            or edge.target_id in conditional
            or "conditional_profiles" in dict(edge.attributes)
        )
        else edge
        for edge in graph.edges
    ]


def _deduplicate(graph: CodeGraph) -> None:
    merged: dict[CodeEdge, set[str]] = {}
    for edge in graph.edges:
        attrs = dict(edge.attributes)
        profiles = json.loads(str(attrs.pop("conditional_profiles", "[]")))
        if profiles:
            edge = replace(edge, confidence=EdgeConfidence.UNCERTAIN)
        edge = replace(edge, attributes=tuple(attrs.items()))
        merged.setdefault(edge, set()).update(profiles)
    graph.edges[:] = [
        replace(
            edge,
            attributes=(*edge.attributes, ("conditional_profiles", json.dumps(sorted(profiles)))),
        )
        if profiles
        else edge
        for edge, profiles in merged.items()
    ]


def _diagnose(graph: CodeGraph, *, limited: bool, recovered: bool) -> None:
    module = next(unit for unit in graph.nodes.values() if unit.kind == NodeKind.MODULE)
    if recovered:
        graph.parse_diagnostics.append(
            ParseDiagnostic(
                graph.language,
                graph.language,
                module.location,
                "syntax_recovery",
                "Recovered conditional callables and owner alternatives from bounded syntactic "
                "profiles; build feasibility and preprocessor control flow remain unknown",
            )
        )
    if limited:
        graph.parse_diagnostics.append(
            ParseDiagnostic(
                graph.language,
                graph.language,
                module.location,
                "unsupported_syntax",
                "Conditional recovery stopped after at most 64 syntactic profiles; "
                "unvisited conditional source remains unknown",
            )
        )


def recover_conditional_profiles(
    parser: Parser, source: bytes, original: Tree, parse_view: ParseView
) -> CodeGraph:
    """Use the first improving whole view, then union verified affected callables."""
    from trailmark.parsers.cpp._block_macros import _tokens

    if not original.root_node.has_error:
        return parse_view(original, source)[0]
    tokens = _tokens(source, original, parser.language)
    if tokens is None:
        return parse_view(original, source)[0]
    groups = _brace_groups(tokens)
    if not groups:
        return parse_view(original, source)[0]
    directives = _conditional_tokens(tokens)
    views = [
        (_profile_tree(parser, source, view), view) for view in profile_views(source, directives)
    ]
    errors = _error_count(original)
    primary = next(
        (index for index, (tree, _) in enumerate(views) if _error_count(tree) < errors), None
    )
    limited = any(not view.complete for _, view in views)
    if primary is None:
        graph = parse_view(original, source)[0]
        _diagnose(graph, limited=limited, recovered=False)
        return graph
    tree, view = views.pop(primary)
    graph, recovered = parse_view(tree, view.source)
    _mark(graph, _affected_ids(graph, recovered, groups), view.evidence)
    for tree, view in views:
        incoming, recovered = parse_view(tree, view.source)
        affected = _affected_ids(incoming, recovered, groups)
        _mark(incoming, affected, view.evidence)
        _merge_profile(graph, incoming, affected)
    _deduplicate(graph)
    mark_conditional_calls(graph)
    _diagnose(graph, limited=limited, recovered=True)
    return graph
