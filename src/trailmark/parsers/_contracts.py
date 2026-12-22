"""Record explicit source contracts independently of typed, checkable requirements."""

from tree_sitter import Node

from trailmark.models.annotations import Annotation, AnnotationKind
from trailmark.models.graph import CodeGraph
from trailmark.parsers._common import make_location, node_text

_KINDS = {
    "requires_clause": AnnotationKind.PRECONDITION,
    "requires_expression": AnnotationKind.PRECONDITION,
    "yield_requires_clause": AnnotationKind.PRECONDITION,
    "ensures_clause": AnnotationKind.POSTCONDITION,
    "ensures_expression": AnnotationKind.POSTCONDITION,
    "yield_ensures_clause": AnnotationKind.POSTCONDITION,
    "requires": AnnotationKind.PRECONDITION,
    "ensures": AnnotationKind.POSTCONDITION,
    "returns": AnnotationKind.POSTCONDITION,
    "raises": AnnotationKind.POSTCONDITION,
}


def add_contract(graph: CodeGraph, owner_id: str, node: Node, file_path: str) -> None:
    """Keep one complete clause selected by its language's declaration parser."""
    if node.has_error or node.is_missing or node.is_error:
        return
    key = node.type
    if key == "contract":  # WhyML
        if not node.children or node.child_by_field_name("body") is None:
            return
        key = node.children[0].type
    elif key == "spec_condition":  # Move
        keyword = node.child_by_field_name("kind")
        if keyword is None or any(child.type == "module" for child in node.children):
            return
        key = node_text(keyword)
    kind = _KINDS.get(key)
    if kind is None:
        return
    language = "verus" if graph.language == "rust" else graph.language
    graph.add_annotation(
        owner_id,
        Annotation(
            kind,
            node_text(node),
            f"parser:{language}",
            location=make_location(node, file_path),
        ),
    )
