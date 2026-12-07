"""Recover bounded trailing declaration annotations without expanding their bodies."""

from __future__ import annotations

import json
import re
from bisect import bisect_left, bisect_right
from dataclasses import asdict
from itertools import accumulate
from typing import TYPE_CHECKING

from tree_sitter import Node, Parser, Tree

from trailmark.models._replace import replace
from trailmark.models.graph import CodeGraph
from trailmark.parsers._binding_index import query_nodes
from trailmark.parsers.c._recovery import _directive_text

if TYPE_CHECKING:
    from trailmark.parsers.cpp._block_macros import _Token
    from trailmark.parsers.cpp._declaration_markers import DeclarationMarker

_UPPER = re.compile(rb"[A-Z][A-Z0-9_]*\Z")
_DEFINE = re.compile(rb"\s*#\s*(define|undef)\s+([A-Z][A-Z0-9_]*)(.*)", re.S)
_LITERAL = re.compile(rb""""(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*' """, re.X)
# Every eligible previous token ends in one of these bytes. Word tokens
# require intervening whitespace or the lexer would join their spellings.
_POSSIBLE_PAIR = re.compile(rb"(?:[)&]\s*|[A-Z0-9_eltd]\s+)(?=([A-Z]))")
_ALTERNATE = re.compile(rb"^[^\S\n]*([%?])", re.M)
_PREVIOUS = frozenset({b")", b"const", b"volatile", b"noexcept", b"override", b"final", b"&"})
_FOLLOWING = frozenset({b"{", b";", b":", b"="})
_DECLARATIONS = frozenset({"function_definition", "declaration", "field_declaration"})


def _balanced_bytes(value: bytes, start: int) -> int | None:
    closing = {40: 41, 91: 93}
    stack = [closing[value[start]]]
    position = start + 1
    while position < len(value) and position - start < 4096:
        byte = value[position]
        if byte in {34, 39}:
            literal = _LITERAL.match(value, position)
            position = literal.end() if literal is not None else len(value)
            continue
        if byte in closing:
            stack.append(closing[byte])
            if len(stack) > 32:
                return None
        elif byte in {41, 93}:
            if byte != stack.pop():
                return None
            if not stack:
                return position + 1
        position += 1
    return None


def _check_attribute_body(body: bytes) -> None:
    body = body.strip()
    if len(body) > 16_384:
        raise ValueError("Annotation definition exceeds 16 KiB")
    while body:
        if body.startswith(b"[["):
            start = 0
        else:
            match = re.match(rb"(?:__attribute__|__declspec)\s*(\()", body)
            if match is None:
                raise ValueError("Macro definition contains more than attributes")
            start = match.start(1)
        end = _balanced_bytes(body, start)
        if end is None:
            raise ValueError("Attribute group exceeds its balanced syntax budget")
        body = body[end:].strip()


def _revoked(tokens: list[_Token]) -> set[bytes]:
    revoked = set()
    for token in tokens:
        if b"#" not in token.text:
            continue
        match = _DEFINE.fullmatch(_directive_text(token.text))
        if match is None:
            continue
        directive, name, body = match.groups()
        if body.startswith(b"("):
            parameters = re.match(rb"\([^()]*\)", body)
            body = body[parameters.end() :] if parameters is not None else b"?"
        if directive == b"undef":
            revoked.add(name)
            continue
        try:
            _check_attribute_body(body)
        except ValueError:
            revoked.add(name)
    return revoked


class _InsideBodyError(Exception):
    """A macro argument crosses an elided body and requires full tokenization."""


def _marker_end(tokens: list[_Token], index: int) -> int | None:
    if tokens[index + 1].text != b"(":
        return index + 1
    depth = 0
    for following in range(index + 1, len(tokens)):
        token = tokens[following]
        if not token.text:
            raise _InsideBodyError
        if token.end - tokens[index].start > 4096 or token.text.lstrip().startswith(b"#"):
            return None
        if token.text == b"(":
            depth += 1
            if depth > 32:
                return None
        elif token.text == b")":
            depth -= 1
            if depth == 0:
                return following + 1
    return None


def _follows(tokens: list[_Token], index: int) -> bool:
    text = tokens[index].text
    return (
        text in _FOLLOWING
        or _UPPER.fullmatch(text) is not None
        or tuple(token.text for token in tokens[index : index + 2]) == (b"-", b">")
    )


def _body_intervals(original: Tree, parser: Parser) -> list[tuple[int, int]]:
    spans = sorted(
        (node.start_byte, node.end_byte)
        for node in query_nodes(
            original.root_node, parser.language, frozenset({"compound_statement"})
        )
    )
    maximums = accumulate((end for _, end in spans), max)
    return [(start, next(maximums)) for start, _ in spans]


def _annotation_tokens(view: bytearray, bodies: list[tuple[int, int]]) -> list[_Token]:
    from trailmark.parsers.cpp._block_macros import _TOKEN, _Token

    # Keep both braces so adjacent declaration tokens see their exact neighbors.
    # Missing braces and unusual recovery spans retain their complete token stream.
    tokens = []
    offset = 0
    for start, end in bodies:
        if start < offset or end - start < 3 or view[start] != 123 or view[end - 1] != 125:
            continue
        tokens.extend(
            _Token(m[0], m.start(), m.end()) for m in _TOKEN.finditer(view, offset, start + 1)
        )
        tokens.append(_Token(b"", start + 1, end - 1))
        offset = end - 1
    tokens.extend(_Token(m[0], m.start(), m.end()) for m in _TOKEN.finditer(view, offset))
    return tokens


def _candidates(source: bytes, original: Tree, parser: Parser) -> list[DeclarationMarker]:
    from trailmark.parsers.cpp._block_macros import _TOKEN, _Token, masked_tokens

    masked = masked_tokens(source, original, parser.language)
    if masked is None:
        raise ValueError("Opaque source cannot establish annotation boundaries")
    view, directives = masked
    if any(view[m.start(1)] == source[m.start(1)] for m in _ALTERNATE.finditer(source)):
        raise ValueError("Alternate directives cannot prove macro definitions")
    bodies = _body_intervals(original, parser)
    starts = [start for start, _ in bodies]
    for match in _POSSIBLE_PAIR.finditer(view):
        marker = match.start(1)
        body = bisect_right(starts, marker) - 1
        if not bodies or marker not in range(*bodies[body]):
            break
    else:
        return []
    revoked = _revoked(directives)

    tokens = _annotation_tokens(view, bodies)
    tokens.extend(directives)
    tokens.sort(key=lambda token: token.start)
    try:
        return _select(tokens, bodies, revoked)
    except _InsideBodyError:
        full = [_Token(m[0], m.start(), m.end()) for m in _TOKEN.finditer(view)]
        return _select(sorted([*full, *directives], key=lambda t: t.start), bodies, revoked)


def _select(
    tokens: list[_Token], bodies: list[tuple[int, int]], revoked: set[bytes]
) -> list[DeclarationMarker]:
    from trailmark.parsers.cpp._declaration_markers import DeclarationMarker

    starts = [start for start, _ in bodies]
    result = []
    index = 1
    while index + 1 < len(tokens):
        token, previous = tokens[index], tokens[index - 1].text
        body = bisect_right(starts, token.start) - 1
        if bodies and token.start in range(*bodies[body]):
            index = bisect_left(tokens, bodies[body][1], key=lambda item: item.start)
            continue
        eligible = (
            token.text not in revoked
            and _UPPER.fullmatch(token.text)
            and (previous in _PREVIOUS or _UPPER.fullmatch(previous))
        )
        end = _marker_end(tokens, index) if eligible else None
        if end is not None and end < len(tokens) and _follows(tokens, end):
            result.append(
                DeclarationMarker(
                    token.text.decode(), token.start, tokens[end - 1].end, "trailing_annotation"
                )
            )
            index = end
        else:
            index += 1
    return result


def _parameter_end(declaration: Node) -> int | None:
    current = declaration.child_by_field_name("declarator")
    for _ in range(32):
        if current is None:
            return None
        if current.type == "function_declarator":
            parameters = current.child_by_field_name("parameters")
            return parameters.end_byte if parameters is not None else None
        current = current.child_by_field_name("declarator")
    return None


def _verified(
    tree: Tree, parser: Parser, markers: list[DeclarationMarker]
) -> list[DeclarationMarker]:
    declarations = sorted(
        (node.start_byte, node.end_byte, end)
        for node in query_nodes(tree.root_node, parser.language, _DECLARATIONS)
        if not node.has_error and (end := _parameter_end(node)) is not None
    )
    starts = [start for start, _, _ in declarations]
    result = []
    for marker in markers:
        index = bisect_right(starts, marker.start_byte) - 1
        if index >= 0:
            _, end, parameters = declarations[index]
            if all(
                point in range(parameters, end)
                for point in (marker.start_byte, marker.end_byte - 1)
            ):
                result.append(marker)
    return result


def recover_trailing_annotations(
    parser: Parser, source: bytes, original: Tree
) -> tuple[Tree, tuple[DeclarationMarker, ...]]:
    """Verify each omitted annotation against an error-free recovered declaration."""
    if not original.root_node.has_error:
        return original, ()
    from trailmark.parsers.cpp._declaration_markers import _exclude

    try:
        candidates = _candidates(source, original, parser)
    except ValueError:
        return original, ()
    for _ in range(4):
        if not candidates:
            break
        recovered = _exclude(parser, original, source, candidates)
        verified = _verified(recovered, parser, candidates)
        if len(verified) == len(candidates):
            return recovered, tuple(verified)
        candidates = verified
    return original, ()


def record_declaration_markers(
    graph: CodeGraph, module_id: str, markers: tuple[DeclarationMarker, ...]
) -> None:
    """Retain source positions and roles as picklable module provenance."""
    unit = graph.nodes[module_id]
    graph.nodes[module_id] = replace(
        unit,
        attributes=(
            *unit.attributes,
            (
                f"{graph.language}_declaration_markers",
                json.dumps([asdict(marker) for marker in markers]),
            ),
        ),
    )
