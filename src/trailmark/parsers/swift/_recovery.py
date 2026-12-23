"""Bounded retries for contextual Swift syntax that can swallow later declarations."""

import re

from tree_sitter import Node, Parser

from trailmark.parsers._binding_index import initialize_bindings

# Match only fixed, single-line tokens. The original tree must also identify
# each candidate as syntax, never as the contents of a string or comment.
_MODIFIERS = re.compile(
    rb"(?<![\w.@])(?:unsafe(?=[ \t]+[\w.$!(&])|"
    rb"__(?:owned|shared)(?=[ \t]+[\w\[(])|"
    rb"__consuming(?=[ \t]+func\b)|"
    rb"nonisolated\(unsafe\)(?=[ \t]+(?:let|var|func)\b))"
    rb"|@_lifetime\([^()\r\n]*\)|@inline\((?:__)?always\)"
)
_ACCESSORS = re.compile(
    rb"(?m)^[ \t]*(?:(borrow|mutate|unsafeAddress|unsafeMutableAddress)"
    rb"|(borrowing)[ \t]+(get))(?=[ \t]*\{)"
)


def _is_modifier(token: Node, text: bytes) -> bool:
    parent = token.parent
    if not parent:
        return False
    if text.startswith(b"@"):
        return token.type == "@" and parent.type == "attribute" and parent.text == text
    if text == b"__consuming":
        return token.type in {"simple_identifier", "wildcard_pattern", "type_identifier"}
    if text in {b"__owned", b"__shared"}:
        # A broken signature can be parsed as a call. Check that the retry
        # places each token inside a parameter before accepting the new tree.
        return token.type in {"type_identifier", "simple_identifier"}
    if text == b"nonisolated(unsafe)":
        return parent.type == "call_expression" and parent.text == text
    if parent.type == "simple_identifier":
        parent = parent.parent
    return (
        token.type == "unsafe"
        and parent is not None
        and parent.type in {"unsafe_expression", "ERROR"}
    )


def _ownership_positions(root: Node, offsets: list[int]) -> bool:
    for start in offsets:
        node = root.named_descendant_for_byte_range(start, start + 1)
        if node is None or node.type not in {"parameter", "lambda_parameter"}:
            return False
    return True


def _accessor_retry(parser: Parser, original: Node, patched: bytearray) -> Node | None:
    """Verify each repaired accessor and its enclosing property or subscript."""
    edits = []
    for match in _ACCESSORS.finditer(bytes(patched)):
        start, end = match.span(2 if match[2] else 1)
        token = original.descendant_for_byte_range(start, end)
        if token is None or token.start_byte != start or token.end_byte != end:
            continue
        if match[2]:
            if token.type == "borrowing":
                patched[start:end] = b" " * (end - start)
                edits.append((match.start(3), "property_declaration"))
            continue
        word = b"get" if match[1] in {b"borrow", b"unsafeAddress"} else b"set"
        patched[start:end] = word.ljust(end - start)
        edits.append((start, "subscript_declaration"))
    if not edits:
        return None
    root = parser.parse(bytes(patched)).root_node
    if root.has_error:
        return None
    for start, owner in edits:
        token = root.descendant_for_byte_range(start, start + 3)
        if token is None or token.type not in {"get", "set"}:
            return None
        parent = token.parent
        for valid in (
            {"getter_specifier", "setter_specifier"},
            {"computed_getter", "computed_setter"},
            {"computed_property"},
            {owner},
        ):
            if parent is None or parent.type not in valid:
                return None
            parent = parent.parent
    return root


def recover_declarations(parser: Parser, source: bytes, root: Node) -> Node:
    """Retain original diagnostics and offsets. Only accept a clean whole-file retry."""
    if not root.has_error:
        return root
    patched = bytearray(source)
    ownership = []
    # An awaited condition inside a task group can swallow subsequent delegate
    # declarations. Only trim the keyword in a simple member comparison.
    for match in re.finditer(rb"\bif[ \t]+(await)(?=[ \t]+\w+\.\w+[ \t]*[!=]=)", source):
        start, end = match.span(1)
        token = root.descendant_for_byte_range(start, end)
        if token is not None and (
            token.type == "await" or (token.is_error and token.start_byte == match.start())
        ):
            patched[start:end] = b" " * (end - start)
    for match in _MODIFIERS.finditer(source):
        start, end = match.span()
        token = root.descendant_for_byte_range(start, start + 1)
        if token is not None and token.start_byte == start and _is_modifier(token, match[0]):
            if match[0] in {b"__owned", b"__shared"}:
                ownership.append(start)
            patched[start:end] = b" " * (end - start)
    recovered = parser.parse(bytes(patched)).root_node if patched != source else root
    if recovered.has_error and (b"subscript" in source or b"borrowing" in source):
        recovered = _accessor_retry(parser, root, patched) or recovered
    if recovered.has_error or not _ownership_positions(recovered, ownership):
        return root
    initialize_bindings(recovered)
    return recovered
