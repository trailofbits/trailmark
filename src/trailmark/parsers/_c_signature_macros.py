"""Recover bounded object-like signature macros without moving source bytes."""

from __future__ import annotations

import re
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING

from tree_sitter import Node, Parser, Tree

from trailmark.models.nodes import Attribute, Parameter, TypeRef

if TYPE_CHECKING:
    from trailmark.parsers.cpp._block_macros import _Token


@dataclass(frozen=True, kw_only=True)
class SignatureMacro:
    """Source-mapped declaration facts; no tree-sitter objects escape the parse."""

    macro: str
    name: str
    start_byte: int
    end_byte: int
    parameters: tuple[Parameter, ...]
    return_type: TypeRef | None
    internal_linkage: bool


_SIGNATURES: ContextVar[Mapping[int, SignatureMacro]] = ContextVar(
    "signature_macros", default=MappingProxyType({})
)
_NAME = re.compile(rb"[A-Za-z_]\w*\Z")


@contextmanager
def signature_scope(signatures: Sequence[SignatureMacro]) -> Generator[None]:
    """Keep expanded declaration facts within exactly one source parse."""
    token = _SIGNATURES.set({fact.start_byte: fact for fact in signatures})
    try:
        yield
    finally:
        _SIGNATURES.reset(token)


def signature_for(node: Node) -> SignatureMacro | None:
    """Look up the expanded signature at a recovered definition's byte offset."""
    return _SIGNATURES.get().get(node.start_byte)


def signature_attributes(node: Node) -> tuple[Attribute, ...]:
    """Retain the macro spelling, expanded alias, and recovery boundary."""
    fact = signature_for(node)
    if fact is None:
        return ()
    return (
        ("signature_macro", fact.macro),
        ("expansion_alias", fact.name),
        ("syntax_recovered", True),
        ("parse_incomplete", True),
    )


def shadows_parameter(occurrence: Node, name: str) -> bool:
    """Expanded parameters also shadow globals inside nested callable bodies."""
    signatures = _SIGNATURES.get()
    return bool(signatures) and any(
        ancestor.type == "function_definition"
        and (fact := signatures.get(ancestor.start_byte)) is not None
        and any(parameter.name == name for parameter in fact.parameters)
        for ancestor in _ancestors(occurrence.parent)
    )


def _ancestors(node: Node | None) -> Generator[Node]:
    while node is not None:
        yield node
        node = node.parent


def _source_view(source: bytes, tree: Tree) -> bytes | None:
    root = tree.root_node
    text = root.text
    if text is None or len(text) != root.end_byte - root.start_byte:
        return None
    view = bytearray(source)
    view[root.start_byte : root.end_byte] = text
    return bytes(view)


def _expander(parser: Parser, original: Tree, path: str) -> Callable[[str, int], str | None]:
    # A file root admits its own definitions but excludes every included header.
    from trailmark.parsers._c_headers import HeaderSources
    from trailmark.parsers.c._macros import DeclarationMacros

    headers = HeaderSources(Path(path), Parser(parser.language))
    return DeclarationMacros(original.root_node, path, headers).expand_object


def _declaration_positions(parser: Parser, tree: Tree, tokens: list[_Token]) -> set[int]:
    from trailmark.parsers._binding_index import query_nodes

    containers = {
        node.start_byte
        for node in query_nodes(
            tree.root_node,
            parser.language,
            frozenset({"declaration_list", "field_declaration_list"}),
        )
    }
    positions: set[int] = set()
    blocks: list[int] = []
    blocked = 0
    for token in tokens:
        if token.text == b"}":
            if not blocks:
                return set()
            blocked -= blocks.pop()
        if not blocked:
            positions.add(token.start)
        if token.text == b"{":
            block = int(token.start not in containers)
            blocks.append(block)
            blocked += block
    return positions


def _candidates(parser: Parser, source: bytes, tree: Tree) -> list[tuple[str, int, int]]:
    from trailmark.parsers.cpp._block_macros import _tokens

    tokens = _tokens(source, tree, parser.language)
    if tokens is None or b"%:" in source or b"??=" in source:
        return []
    positions = _declaration_positions(parser, tree, tokens)
    candidates = []
    for token, following in zip(tokens, tokens[1:], strict=False):
        if len(token.text) < 5 or _NAME.fullmatch(token.text) is None or following.text != b"{":
            continue
        if token.start not in positions:
            continue
        line = source.rfind(b"\n", 0, token.start) + 1
        if not source[line : token.start].strip():
            candidates.append((token.text.decode(), token.start, token.end))
    return candidates


def _parameters(node: Node, language: str) -> tuple[tuple[Parameter, ...], TypeRef | None]:
    if language == "cpp":
        from trailmark.parsers.cpp.parser import _extract_parameters, _extract_return_type
    elif language == "objc":
        from trailmark.parsers.c.parser import _extract_parameters
        from trailmark.parsers.objc.parser import (
            _extract_c_return_type as _extract_return_type,
        )
    else:
        from trailmark.parsers.c.parser import _extract_parameters, _extract_return_type

    return tuple(_extract_parameters(node)), _extract_return_type(node)


def _signature(
    parser: Parser, expanded: str, macro: str, start: int, *, language: str
) -> SignatureMacro | None:
    from trailmark.parsers.c._macros import _expanded_function

    parsed = _expanded_function(Parser(parser.language), expanded)
    if parsed is None:
        return None
    node, name = parsed
    try:
        _check_signature_depth(node)
    except ValueError:
        return None
    parameters, return_type = _parameters(node, language)
    return SignatureMacro(
        macro=macro,
        name=name,
        start_byte=start,
        end_byte=start,
        parameters=parameters,
        return_type=return_type,
        internal_linkage=any(
            child.type == "storage_class_specifier" and child.text == b"static"
            for child in node.named_children
        ),
    )


def _check_signature_depth(node: Node) -> None:
    pending = [(node, 0)]
    while pending:
        current, depth = pending.pop()
        if depth > 128:
            raise ValueError("Expanded signature exceeds syntax nesting limit (128)")
        pending.extend((child, depth + 1) for child in current.named_children)


def recover_signature_macros(
    parser: Parser,
    source: bytes,
    tree: Tree,
    *,
    path: str,
    language: str,
    expand: Callable[[str, int], str | None] | None = None,
) -> tuple[Tree, tuple[SignatureMacro, ...]]:
    """Reparse one same-length placeholder view and verify each recovered definition."""
    from dataclasses import replace

    from trailmark.parsers._binding_index import query_nodes

    if not tree.root_node.has_error:
        return tree, ()
    view = _source_view(source, tree)
    if view is None:
        return tree, ()
    expand = _expander(parser, tree, path) if expand is None else expand
    masked, facts = bytearray(view), {}
    for macro, start, end in _candidates(parser, view, tree):
        expanded = expand(macro, start)
        fact = _signature(parser, expanded, macro, start, language=language) if expanded else None
        if fact is not None:
            masked[start:end] = b"_ _()" + b" " * (end - start - 5)
            facts[start] = fact
    if not facts:
        return tree, ()
    bounded = Parser(parser.language)
    bounded.included_ranges = tree.included_ranges
    recovered = bounded.parse(bytes(masked))
    functions = query_nodes(
        recovered.root_node, parser.language, frozenset({"function_definition"})
    )
    verified = {
        node.start_byte: node.end_byte
        for node in functions
        if node.start_byte in facts and not node.has_error
    }
    if facts.keys() != verified.keys():
        return tree, ()
    return recovered, tuple(
        replace(fact, end_byte=verified[start]) for start, fact in facts.items()
    )
