"""Located C-family function values, separate from immediate invocation."""

from __future__ import annotations

from collections.abc import Callable

from tree_sitter import Node

from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind
from trailmark.parsers._binding_index import child_syntax_nodes, lexical_declaration
from trailmark.parsers._c_headers import function_prototype_name
from trailmark.parsers._common import make_location, node_text

_SCOPES = frozenset(
    {"translation_unit", "function_definition", "compound_statement", "for_statement"}
)
# Parents from which _value_context can continue; it rejects any other parent.
_VALUE_PARENTS = frozenset(
    {
        "argument_list",
        "init_declarator",
        "assignment_expression",
        "parenthesized_expression",
        "initializer_list",
        "pointer_expression",
        "initializer_pair",
        "cast_expression",
    }
)
_DECLARATIONS = (
    ("declaration", "declarator"),
    ("init_declarator", "declarator"),
    ("function_definition", "declarator"),
    ("type_definition", "declarator"),
    ("enumerator", "name"),
)


# Syntax this module queries in a whole file: its scope index and value candidates.
REFERENCE_SYNTAX = _SCOPES | {name for name, _ in _DECLARATIONS}
REFERENCE_CANDIDATES = ("identifier", _VALUE_PARENTS)


def collect_function_references(
    root: Node,
    module: str,
    graph: CodeGraph,
    *,
    exclude: Callable[[Node], bool] | None = None,
) -> None:
    """Retain literal values in initializers, assignments, and call arguments.

    Unbound names are staged for the ordinary visibility-aware directory
    linker. Names without a represented function or a function declaration
    are discarded there; variables and callback parameters are never rebound.
    """
    units = [
        unit for unit in graph.nodes.values() if unit.kind in {NodeKind.FUNCTION, NodeKind.METHOD}
    ]
    local = {unit.name: unit.id for unit in units if unit.kind == NodeKind.FUNCTION}
    spans = [
        (
            (unit.location.start_line, unit.location.start_col or 0),
            (unit.location.end_line, unit.location.end_col or 0),
            unit.location.end_line - unit.location.start_line,
            unit,
        )
        for unit in units
    ]
    for node in child_syntax_nodes(root, "identifier", _VALUE_PARENTS):
        context = _value_context(node)
        if context is None or (exclude is not None and exclude(node)):
            continue
        location = make_location(node, graph.nodes[module].location.file_path)
        # The innermost enclosing callable by line span; the first one wins ties,
        # as min() would.
        point = (location.start_line, location.start_col or 0)
        owner = graph.nodes[module]
        best: int | None = None
        for start, end, size, unit in spans:
            if start <= point <= end and (best is None or size < best):
                owner, best = unit, size
        name = node_text(node)
        if name in {parameter.name for parameter in owner.parameters}:
            continue
        declaration = lexical_declaration(node, name, scopes=_SCOPES, declarations=_DECLARATIONS)
        prototype = declaration is not None and function_prototype_name(declaration) is not None
        if declaration is not None and declaration.type != "function_definition" and not prototype:
            continue
        attributes = [
            ("literal_callable", True),
            ("reference_context", context),
            ("symbol", name),
        ]
        if prototype:
            attributes.append(("literal_callable_declared", True))
        graph.edges.append(
            CodeEdge(
                owner.id,
                local.get(name, f"{module}:{name}"),
                EdgeKind.REFERENCES,
                EdgeConfidence.INFERRED,
                location,
                tuple(attributes),
            )
        )


def _value_context(node: Node) -> str | None:
    child, parent = node, node.parent
    while parent is not None:
        if parent.type == "argument_list":
            return "callback_argument"
        if parent.type == "init_declarator" and parent.child_by_field_name("value") == child:
            return "initializer"
        if parent.type == "assignment_expression" and parent.child_by_field_name("right") == child:
            return "assignment"
        if parent.type in {"parenthesized_expression", "initializer_list"}:
            pass
        elif (
            parent.type == "pointer_expression"
            and (operator := parent.child_by_field_name("operator")) is not None
        ):
            if operator.text != b"&":
                return None
        elif parent.type in {"initializer_pair", "cast_expression"}:
            if parent.child_by_field_name("value") != child:
                return None
        else:
            return None
        child, parent = parent, parent.parent
    return None
