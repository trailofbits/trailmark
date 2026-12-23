"""Decode Rust attribute token trees without expanding macros or evaluating cfg."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

from tree_sitter import Node

from trailmark.parsers._binding_index import lexical_declaration
from trailmark.parsers._common import node_text

type Path = tuple[str, ...]

VALUE_SCOPES = frozenset(
    {"block", "function_item", "closure_expression", "for_expression", "match_arm"}
)
VALUE_BINDINGS = (
    ("let_declaration", "pattern"),
    ("parameter", "pattern"),
    ("for_expression", "pattern"),
    ("match_arm", "pattern"),
)


@dataclass(frozen=True)
class Attribute:
    """A direct attribute or one of the guarded attributes inside cfg_attr."""

    path: Path
    arguments: Node | None
    first: Node
    last: Node
    guards: tuple[str, ...] = ()


def path_parts(node: Node) -> Path:
    """Keep a leading :: so that absolute paths bypass local imports."""
    parts: list[str] = []
    pending = [node]
    while pending:
        part = pending.pop()
        if part.type in {"scoped_identifier", "scoped_type_identifier"}:
            if part.children[0].type == "::":
                parts.append("")
            pending.extend(reversed(part.named_children))
        elif not part.is_extra:
            parts.append(node_text(part).removeprefix("r#"))
    return tuple(parts)


def shadowed_callee(call: Node, name: str) -> bool:
    """Check for local values before looking up a named verification function."""
    return (
        lexical_declaration(call, name, scopes=VALUE_SCOPES, declarations=VALUE_BINDINGS)
        is not None
    )


def tokens(tree: Node) -> list[Node]:
    """Strip the delimiters and trivia. Nested token trees stay indivisible."""
    return [n for n in tree.children[1:-1] if not n.is_extra]


def _text(nodes: list[Node], data: bytes) -> str:
    return data[nodes[0].start_byte : nodes[-1].end_byte].decode("utf-8", errors="replace")


def _nested(tree: Node, guards: tuple[str, ...], data: bytes) -> Iterator[Attribute]:
    parts: list[list[Node]] = [[]]
    for token in tokens(tree):
        if token.type == ",":
            parts.append([])
        else:
            parts[-1].append(token)
    if not parts[0]:
        return
    guards = (*guards, _text(parts[0], data))
    for item in parts[1:]:
        if not item:
            continue
        args = item[-1] if item[-1].type == "token_tree" else None
        path = item[:-1] if args else item
        absolute = path and path[0].type == "::"
        if absolute:
            path = path[1:]
        if len(path) % 2 != 1 or any(n.type != "::" for n in path[1::2]):
            continue
        if any(n.type != "identifier" for n in path[::2]):
            continue
        names = tuple(node_text(n).removeprefix("r#") for n in path[::2])
        yield Attribute(("", *names) if absolute else names, args, item[0], item[-1], guards)


def attributes(node: Node, data: bytes) -> list[Attribute]:
    """Collect contiguous outer attributes, crossing only comments."""
    parent = node.parent
    if parent is not None and parent.type == "expression_statement":
        node = parent
    previous = node.prev_named_sibling
    pending: list[Attribute] = []
    while previous is not None:
        if previous.type == "attribute_item" and not previous.has_error:
            item = next((c for c in previous.named_children if c.type == "attribute"), None)
            if item is not None and item.child_by_field_name("value") is None:
                name = next((c for c in item.named_children if not c.is_extra), None)
                if name is not None:
                    pending.append(
                        Attribute(
                            path_parts(name),
                            item.child_by_field_name("arguments"),
                            previous,
                            previous,
                        )
                    )
        elif previous.is_error or not previous.is_extra:
            break
        previous = previous.prev_named_sibling
    result: list[Attribute] = []
    while pending:
        attr = pending.pop()
        if attr.path == ("cfg_attr",) and attr.arguments is not None:
            pending.extend(reversed(list(_nested(attr.arguments, attr.guards, data))))
        else:
            result.append(attr)
    return result


def cfg_guards(items: list[Attribute], data: bytes) -> tuple[str, ...]:
    return tuple(
        _text(parts, data)
        for attr in items
        if attr.path == ("cfg",)
        and not attr.guards
        and attr.arguments is not None
        and (parts := tokens(attr.arguments))
    )


def _field_start(parts: list[Node], index: int) -> bool:
    # A guard or a final dangling name belongs to the next, possibly truncated field.
    return parts[index].type == "#" or (
        parts[index].type == "identifier"
        and (index + 1 == len(parts) or parts[index + 1].type == ":")
    )


def spec_fields(tree: Node, data: bytes) -> Iterator[tuple[str, Node, Node, tuple[str, ...]]]:
    """Anodized fields can contain closures, generic arguments and lists with commas."""
    parts = tokens(tree)
    start = 0
    parameters = False
    for i, part in enumerate(parts):
        if part.type == "|" and i and (parameters or parts[i - 1].type in {":", "move"}):
            parameters = not parameters
        if parameters:
            continue
        if i + 1 == len(parts):
            end = i if part.type == "," else i + 1
        elif part.type == "," and _field_start(parts, i + 1):
            end = i
        else:
            continue
        guards = []
        while (
            start + 1 < end and parts[start].type == "#" and parts[start + 1].type == "token_tree"
        ):
            guard = tokens(parts[start + 1])
            if (
                len(guard) == 2
                and node_text(guard[0]) == "cfg"
                and guard[1].type == "token_tree"
                and (predicate := tokens(guard[1]))
            ):
                guards.append(_text(predicate, data))
            else:
                break
            start += 2
        if start + 2 < end and parts[start].type == "identifier" and parts[start + 1].type == ":":
            yield node_text(parts[start]), parts[start], parts[end - 1], tuple(guards)
        start = i + 1
