"""Recover simple FunC wildcard catch parameters missing from the grammar."""

from __future__ import annotations

import re
from dataclasses import replace

from tree_sitter import Node, Parser, Tree

from trailmark.models.graph import CodeGraph
from trailmark.parsers._binding_index import syntax_nodes

# Restrict the fallback to one or two simple operands.
_HEADER = re.compile(rb"catch\s*(?:\(\s*([a-zA-Z_]\w*)\s*(?:,\s*([a-zA-Z_]\w*)\s*)?\)|(_))\s*\{")
# The grammar can accept a keyword as the first identifier in a catch.
# https://github.com/ton-blockchain/ton/blob/master/crypto/func/keywords.cpp
_KEYWORDS = frozenset(
    b"return var repeat do while until try catch if ifnot then else elseif elseifnot "
    b"int cell slice builder cont tuple type forall extern global asm impure inline "
    b"inline_ref auto_apply method_id operator infix infixl infixr const".split()
)
type _Headers = dict[tuple[int, int | None], str]


def _mask_header(root: Node, match: re.Match[bytes], view: bytearray) -> bool:
    """Require the original tokens to agree with each operand, including its extent."""
    marks = []
    for index in (1, 2, 3):
        if not match[index]:
            continue
        start, end = match.span(index)
        token = root.descendant_for_byte_range(start, end)
        kind = "underscore" if match[index] == b"_" else "identifier"
        if (
            token is None
            or match[index] in _KEYWORDS
            or token.type != kind
            or (token.start_byte, token.end_byte) != (start, end)
        ):
            return False
        if kind == "underscore":
            marks.append(start)
    if match[3]:
        # A bare underscore needs room for both parentheses without moving a newline.
        point = marks[0]
        if view[point - 1] not in b" \t" or view[point + 1] not in b" \t":
            return False
        view[point - 1 : point + 2] = b"(x)"
    else:
        for point in marks:
            view[point] = ord("x")
    return True


def parse_with_wildcard_catches(parser: Parser, source: bytes) -> tuple[Tree, _Headers]:
    """Retry once, accepting only a clean tree with the same catch positions."""
    original = parser.parse(source)
    root = original.root_node
    if not root.has_error or b"catch" not in source or b"_" not in source:
        return original, {}
    view = bytearray(source)
    headers: _Headers = {}
    for keyword in syntax_nodes(root, frozenset(), tokens=frozenset({"catch"})):
        match = _HEADER.match(source, keyword.start_byte)
        if not match or not _mask_header(root, match, view):
            return original, {}
        if b"_" in match.groups():
            row, col = keyword.start_point
            headers[row + 1, col] = match[0][:-1].rstrip().decode()
    if not headers:
        return original, {}
    candidate = parser.parse(bytes(view))
    if candidate.root_node.has_error:
        return original, {}
    catches = {
        (node.start_point.row + 1, node.start_point.column)
        for node in syntax_nodes(candidate.root_node, frozenset(), tokens=frozenset({"catch"}))
        if node.parent and node.parent.type == "try_statement"
    }
    if not headers.keys() <= catches:
        return original, {}
    return candidate, headers


def restore_headers(graph: CodeGraph, headers: _Headers) -> None:
    """Keep original source expressions in the events used by queries and traces."""
    for owner, unit in graph.nodes.items():
        if not unit.exception_events:
            continue
        events = list(unit.exception_events)
        for index, event in enumerate(unit.exception_events):
            position = event.location.start_line, event.location.start_col
            if event.syntax == "catch" and position in headers:
                events[index] = replace(event, expression=headers[position])
        updated = tuple(events)
        if updated != unit.exception_events:
            graph.nodes[owner] = replace(unit, exception_events=updated)
