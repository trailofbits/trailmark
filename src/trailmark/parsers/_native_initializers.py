"""Retain explicit native startup declarations before releasing the source tree."""

from collections.abc import Iterator

from tree_sitter import Node

from trailmark._paths import lower_suffix
from trailmark.models._parsing import NativeInitializer
from trailmark.models.graph import CodeGraph
from trailmark.parsers._binding_index import syntax_nodes
from trailmark.parsers._common import first_child_by_type, make_location, node_text
from trailmark.parsers.c._macros import _undef_name

_DIRECTIVES = frozenset({"preproc_def", "preproc_function_def", "preproc_call"})
_CONSTRUCTORS = frozenset({"function_definition", "declaration"}) | _DIRECTIVES
_METHODS = frozenset({"method_definition"}) | _DIRECTIVES
_NAMES = frozenset({"constructor", "__constructor__"})
_SCOPES = frozenset(
    {
        "translation_unit",
        "declaration_list",
        "namespace_definition",
        "linkage_specification",
        "field_declaration_list",
        "class_specifier",
        "struct_specifier",
        "union_specifier",
    }
)


def _ancestors(node: Node) -> Iterator[Node]:
    current = node.parent
    while current:
        yield current
        current = current.parent


def _guarded(node: Node) -> bool:
    return any(parent.type.startswith("preproc_") for parent in _ancestors(node))


def _declarations(root: Node, types: frozenset[str]) -> Iterator[tuple[Node, set[str]]]:
    """Avoid treating locally redefined keywords and selectors as literal markers."""
    macros: set[str] = set()
    for node in syntax_nodes(root, types):
        if node.type == "preproc_call":
            if (name := _undef_name(node)) and not _guarded(node):
                macros.discard(name)
        elif node.type in _DIRECTIVES:
            if identifier := node.child_by_field_name("name"):
                macros.add(node_text(identifier))
        elif not node.has_error:
            yield node, macros


def _valid_arguments(item: Node) -> bool:
    """A priority can be a single integer expression. Do not evaluate it."""
    arguments = first_child_by_type(item, "argument_list")
    if not arguments:
        return True
    args = [arg for arg in arguments.named_children if not arg.is_extra]
    return not args or (len(args) == 1 and args[0].type != "string_literal")


def _constructor_sites(group: Node, macros: set[str]) -> Iterator[Node]:
    if group.type == "attribute_specifier":
        if node_text(group.child(0)) in macros:
            return
        arguments = first_child_by_type(group, "argument_list")
        if arguments:
            for item in arguments.named_children:
                name = item.child_by_field_name("function") or item
                if name.type == "identifier" and node_text(name) in _NAMES - macros:
                    yield item
    elif group.type == "attribute_declaration":
        namespace = None
        for item in group.named_children:
            namespace = item.child_by_field_name("namespace") or namespace
            prefix = item.child_by_field_name("prefix") or namespace
            name = item.child_by_field_name("name")
            if (
                prefix
                and node_text(prefix) in {"gnu", "__gnu__"} - macros
                and name
                and node_text(name) in _NAMES - macros
            ):
                yield item


def _attributes(node: Node, declarator: Node, name: Node, macros: set[str]) -> Iterator[Node]:
    """Inspect declaration attributes, excluding type and parameter attributes."""
    for owner in (node, declarator, name):
        leading = True
        for group in owner.named_children:
            if group.type == "attribute_specifier" or (
                group.type == "attribute_declaration"
                and (owner.type == "attributed_declarator" or (owner == node and leading))
            ):
                yield from _constructor_sites(group, macros)
            elif not group.is_extra:
                leading = False


def _no_args(declarator: Node) -> bool:
    parameters = declarator.child_by_field_name("parameters")
    if not parameters:
        return False
    params = [p for p in parameters.named_children if not p.is_extra]
    return not params or (len(params) == 1 and params[0].text == b"void")


def _constructors(root: Node) -> Iterator[tuple[Node, str, Node]]:
    """Bind a prior void(void) prototype only to one matching body in the same scope."""
    prototypes: dict[tuple[int, str], list[Node]] = {}
    definitions: dict[tuple[int, str], list[Node]] = {}
    for node, macros in _declarations(root, _CONSTRUCTORS):
        declarators = node.children_by_field_name("declarator")
        if len(declarators) != 1 or declarators[0].type != "function_declarator":
            continue
        if any(
            parent.type not in _SCOPES and not parent.type.startswith("preproc_")
            for parent in _ancestors(node)
        ):
            continue
        declarator = declarators[0]
        name = declarator.child_by_field_name("declarator")
        if not name or not node.parent:
            continue
        ident = name.named_child(0) if name.type == "attributed_declarator" else name
        if ident.type not in {"identifier", "field_identifier"}:
            continue
        if ident.type == "field_identifier" and not any(
            c.type == "storage_class_specifier" and c.text == b"static" for c in node.named_children
        ):
            continue
        symbol = node_text(ident)
        if symbol in macros:
            continue
        sites = [s for s in _attributes(node, declarator, name, macros) if _valid_arguments(s)]
        if node.type == "function_definition":
            for site in sites:
                yield node, symbol, site
        result = node.child_by_field_name("type")
        if not result or result.text != b"void" or not _no_args(declarator):
            continue
        key = node.parent.id, symbol
        if node.type == "declaration" and sites:
            prototypes.setdefault(key, []).extend(sites)
        elif node.type == "function_definition":
            definitions.setdefault(key, []).append(node)
    for key, sites in prototypes.items():
        bodies = definitions.get(key, ())
        if len(bodies) == 1:
            for site in sites:
                if site.start_byte < bodies[0].start_byte:
                    yield bodies[0], key[1], site


def _loads(root: Node) -> Iterator[tuple[Node, Node, Node | None]]:
    for node, macros in _declarations(root, _METHODS):
        if (
            "load" in macros
            or node.child(0).type != "+"
            or first_child_by_type(node, "method_parameter")
        ):
            continue
        selector = first_child_by_type(node, "identifier")
        if (
            not selector
            or selector.text != b"load"
            or not first_child_by_type(node, "compound_statement")
        ):
            continue
        owner = next((p for p in _ancestors(node) if p.type == "class_implementation"), None)
        if owner:
            yield node, selector, owner.child_by_field_name("category")


def collect_native_initializers(root: Node, path: str, graph: CodeGraph, source: bytes) -> None:
    """Keep only markers spelled out at the original byte offsets."""
    markers = graph._parse_state.native_initializers
    header = lower_suffix(path) in {".h", ".hpp", ".hh", ".hxx"}
    if graph.language == "objc":
        if b"load" not in source:
            return
        for method, selector, category in _loads(root):
            if source[selector.start_byte : selector.end_byte] == selector.text:
                markers[make_location(method, path)] = [
                    NativeInitializer(
                        "objc",
                        "load",
                        make_location(selector, path),
                        header or _guarded(method),
                        category=node_text(category) if category else None,
                    )
                ]
    elif b"constructor" in source and (b"__attribute" in source or b"[[" in source):
        for body, symbol, site in _constructors(root):
            if source[site.start_byte : site.end_byte] == site.text:
                markers.setdefault(make_location(body, path), []).append(
                    NativeInitializer(
                        graph.language,
                        symbol,
                        make_location(site, path),
                        header or _guarded(body),
                        attribute=node_text(site),
                    )
                )
