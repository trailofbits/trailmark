"""Keep literal Objective-C methods visible after opaque declaration macros."""

import re
from itertools import pairwise

from tree_sitter import Parser, Tree

from trailmark.parsers._binding_index import query_nodes
from trailmark.parsers._c_trailing_annotations import _balanced_bytes
from trailmark.parsers.cpp._declaration_markers import DeclarationMarker, _exclude
from trailmark.parsers.objc._enum_macros import _tokens

_IMPLEMENTATION = re.compile(rb"(?m)^[ \t]*(@implementation)[ \t]+\w+(?:[ \t]*\(\w+\))?[ \t]*\r?\n")
_INVOCATION = re.compile(rb"\s*([A-Z][A-Z0-9_]*)[ \t]*(\()")
_PLATFORM = rb"[A-Za-z]+\(\d+(?:\.\d+){0,2}\)"
_AVAILABLE = re.compile(
    rb"\b((?:[A-Z][A-Z0-9_]*_)?API_AVAILABLE)\(\s*"
    + _PLATFORM
    + rb"(?:\s*,\s*"
    + _PLATFORM
    + rb")*\s*\)(?=\s*[;{])"
)
_DIRECTIVE = re.compile(rb"(?m)^[ \t]*#[ \t]*(define|undef)[ \t]+(\w+)")
_OWNER_CHANGE = re.compile(rb"@\s*(?:end|implementation|interface|protocol)\b")


def _leading_macros(
    source: bytes, tree: Tree, parser: Parser, starts: set[int], revoked: set[bytes]
) -> list[DeclarationMarker]:
    """Only skip a prefix of standalone, locally defined function-like macros."""
    defined: dict[bytes, int] = {}
    for node in query_nodes(tree.root_node, parser.language, frozenset({"preproc_function_def"})):
        identifier = node.child_by_field_name("name")
        if identifier is None or not identifier.text:
            continue
        # A macro that closes the current class can change the owner of every
        # method that follows it. Skipping it would silently transfer those calls.
        body = re.sub(rb"\\\r?\n", b"", node.text or b"")
        if identifier.text in defined or _OWNER_CHANGE.search(body):
            revoked.add(identifier.text)
        defined[identifier.text] = node.start_byte
    markers = []
    for header in _IMPLEMENTATION.finditer(source):
        if header.start(1) not in starts or source.endswith(
            (b"\\\n", b"\\\r\n"), 0, header.start()
        ):
            continue
        cursor = header.end()
        while match := _INVOCATION.match(source, cursor):
            name, start = match[1], match.start(1)
            if start not in starts or name in revoked or defined.get(name, start) >= start:
                break
            end = _balanced_bytes(source, match.start(2))
            if end is None or re.search(rb"[{};#\\]|/\*|//", source[start:end]):
                break
            newline = source.find(b"\n", end)
            if newline < 0 or source[end:newline].strip():
                break
            markers.append(DeclarationMarker(name.decode(), start, end, "implementation_macro"))
            cursor = end
    return markers


def _verified(tree: Tree, marker: DeclarationMarker) -> bool:
    node = tree.root_node.descendant_for_byte_range(marker.start_byte, marker.end_byte)
    if node is None:
        return False
    if marker.role == "implementation_macro":
        return (
            node.type == "class_implementation"
            and node.children[-1].type == "@end"
            and not node.children[-1].is_missing
        )
    if node.has_error:
        return False
    if node.type == "struct_declaration":
        return node.parent is not None and node.parent.type == "property_declaration"
    return node.type in {"type_definition", "method_definition", "method_declaration"}


def recover_implementation_macros(
    parser: Parser, source: bytes, original: Tree
) -> tuple[Tree, tuple[DeclarationMarker, ...]]:
    """Reparse physical ranges only when doing so restores literal methods."""
    if not original.root_node.has_error or b"@implementation" not in source:
        return original, ()
    starts = {match.start() for match in _tokens(source) or ()}
    directives = [(m[1], m[2]) for m in _DIRECTIVE.finditer(source)]
    revoked = {name for action, name in directives if action == b"undef"}
    markers = _leading_macros(source, original, parser, starts, revoked)
    local = {name for _, name in directives}
    markers.extend(
        DeclarationMarker(m[1].decode(), m.start(), m.end(), "availability")
        for m in _AVAILABLE.finditer(source)
        if m.start() in starts and m[1] not in local
    )
    if not markers or len(markers) > 64:
        return original, ()
    markers.sort(key=lambda marker: marker.start_byte)
    if any(first.end_byte > second.start_byte for first, second in pairwise(markers)):
        return original, ()
    recovered = _exclude(parser, original, source, markers)

    def methods(tree: Tree) -> set[int]:
        return {
            node.start_byte
            for node in query_nodes(
                tree.root_node, parser.language, frozenset({"method_definition"})
            )
            if not node.has_error
        }

    if methods(original) < methods(recovered) and all(_verified(recovered, m) for m in markers):
        return recovered, tuple(markers)
    return original, ()
