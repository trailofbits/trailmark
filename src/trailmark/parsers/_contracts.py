"""Record exact source clauses selected by each frontend, independently of typed policies."""

from tree_sitter import Node

from trailmark.models.annotations import Annotation, AnnotationKind, ContractScope
from trailmark.models.diagnostics import ParseDiagnostic
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import SourceLocation
from trailmark.parsers._common import make_location


def span(first: Node, last: Node, path: str) -> SourceLocation:
    """Use tree-sitter's byte columns, including for slices of a larger syntax node."""
    return SourceLocation(
        path,
        first.start_point.row + 1,
        last.end_point.row + 1,
        first.start_point.column,
        last.end_point.column,
    )


def add_contract(
    graph: CodeGraph,
    owner: str,
    node: Node,
    path: str,
    kind: AnnotationKind,
    *,
    framework: str | None = None,
    keyword: str | None = None,
    scope: ContractScope | None = None,
    enclosing: Node | SourceLocation | None = None,
    guards: tuple[str, ...] = (),
    candidate: bool = False,
    data: bytes | None = None,
    last: Node | None = None,
) -> None:
    """Record a complete clause or an explicit inclusive range of syntax tokens."""
    end = last if last is not None else node
    if node.has_error or end.has_error or end.end_byte <= node.start_byte:
        return
    if data is None:
        if last is not None:
            raise ValueError("A partial clause needs the original source buffer")
        raw = node.text
    else:
        raw = data[node.start_byte : end.end_byte]
    if not raw:
        return
    location = span(node, end, path)
    try:
        description = raw.decode("utf-8")
    except UnicodeDecodeError:
        graph.parse_diagnostics.append(
            ParseDiagnostic(
                graph.language,
                framework or graph.language,
                location,
                "unsupported",
                "Invalid UTF-8 in verification clause",
            )
        )
        return
    outer = make_location(enclosing, path) if isinstance(enclosing, Node) else enclosing
    graph.add_annotation(
        owner,
        Annotation(
            AnnotationKind.CONTRACT_CANDIDATE if candidate else kind,
            description,
            f"parser:{graph.language if candidate else framework or graph.language}",
            location=location,
            keyword=keyword,
            scope=scope,
            enclosing_location=outer,
            guards=guards,
            possible_kind=kind if candidate else None,
            confidence="uncertain" if candidate else None,
        ),
    )


def _position(annotation: Annotation) -> tuple[int, int]:
    location = annotation.location
    return (location.start_line, location.start_col or 0) if location else (0, 0)


def order_contracts(graph: CodeGraph) -> None:
    """Merge parser passes in stable source order before adding any user annotations."""
    for clauses in graph.annotations.values():
        clauses.sort(key=_position)
