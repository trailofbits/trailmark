"""C-family export syntax shared by the parsers and entrypoint detection.

Entrypoint detection needs each C/C++ callable's export attributes and linkage.
The parser already holds the unmodified tree that detection would otherwise
parse again, so it records these facts once, keyed like
``DeclarationCache``: the outermost callable starting at each 1-based point.
"""

from __future__ import annotations

from hashlib import sha256

from tree_sitter import Language, Node

from trailmark.models._parsing import CDeclarationIndex, CExportFacts
from trailmark.models.nodes import NodeKind
from trailmark.parsers._binding_index import query_nodes, sort_syntax

# Must equal ``_entrypoint_declarations._CALLABLE_NODES``; absent kinds are ignored.
CALLABLE_NODES = frozenset(
    {
        "function_definition",
        "function_item",
        "function_declaration",
        "generator_function_declaration",
        "function_expression",
        "generator_function",
        "arrow_function",
        "method_definition",
        "method_declaration",
        "constructor_declaration",
        "local_function_statement",
        "method_signature",
        "function_signature",
    }
)
_DECLARATOR_PATH = frozenset(
    {
        "function_declarator",
        "pointer_declarator",
        "reference_declarator",
        "parenthesized_declarator",
        "attributed_declarator",
        "attribute_specifier",
        "attribute_declaration",
        "ms_declspec_modifier",
    }
)


def _text(node: Node) -> str:
    return (node.text or b"").decode("utf-8", errors="replace")


def c_export_facts(node: Node) -> CExportFacts:
    """Inspect actual export attributes and C linkage, excluding literals."""
    markers: list[str] = []
    pending = [node]
    while pending:
        current = pending.pop()
        if current.type == "attribute_specifier":
            for group in current.named_children:
                if group.type == "argument_list":
                    markers.extend(
                        _text(item)
                        for item in group.named_children
                        if item.type == "call_expression"
                    )
        elif current.type == "attribute_declaration":
            markers.extend(
                _text(item) for item in current.named_children if item.type == "attribute"
            )
        elif current.type == "ms_declspec_modifier":
            markers.append(_text(current))
        else:
            pending.extend(
                child for child in current.named_children if child.type in _DECLARATOR_PATH
            )
    qualified = False
    declarator = node.child_by_field_name("declarator")
    while declarator is not None:
        if declarator.type == "qualified_identifier":
            qualified = True
            break
        declarator = declarator.child_by_field_name("declarator")
    static = any(
        child.type == "storage_class_specifier" and _text(child) == "static"
        for child in node.named_children
    )
    extern_c = False
    owner = node.parent
    while owner is not None:
        if owner.type in CALLABLE_NODES or owner.type in {
            "class_specifier",
            "struct_specifier",
            "union_specifier",
        }:
            break
        if owner.type == "linkage_specification":
            value = owner.child_by_field_name("value")
            extern_c = value is not None and _text(value) == '"C"'
            break
        owner = owner.parent
    return CExportFacts(tuple(markers), qualified, static, extern_c)


def c_export_markers(facts: CExportFacts, kind: NodeKind) -> list[str]:
    """Class members retain C++ linkage even inside an extern "C" block.

    A qualified definition may be an out-of-class member; without type
    resolution, do not infer C linkage for it from an enclosing block.
    """
    result = [] if facts.static and kind != NodeKind.METHOD else list(facts.markers)
    if facts.qualified or kind == NodeKind.METHOD or facts.static:
        return result
    if facts.extern_c:
        result.append('extern "C"')
    return result


def index_c_declarations(
    root: Node, language: Language | None, grammar: str, source: bytes
) -> CDeclarationIndex:
    """Index the outermost callable at each start point, as a pre-order walk would."""
    nodes = query_nodes(root, language, CALLABLE_NODES)
    sort_syntax(nodes)
    facts: dict[tuple[int, int], CExportFacts] = {}
    for node in nodes:
        point = (node.start_point.row + 1, node.start_point.column)
        if point not in facts:
            facts[point] = c_export_facts(node)
    return CDeclarationIndex(grammar, sha256(source).digest(), facts)
