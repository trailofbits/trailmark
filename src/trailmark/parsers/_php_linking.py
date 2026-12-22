"""Link PHP calls by qualified name, including PHP's free-function fallback."""

from dataclasses import replace

from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind
from trailmark.parsers._php_names import PhpDeclarations, php_key


def link_php_calls(graph: CodeGraph) -> None:
    from trailmark.parsers.php._includes import link_php_includes

    link_php_includes(graph)
    owners = {e.target_id: e.source_id for e in graph.edges if e.kind == EdgeKind.CONTAINS}
    declarations = PhpDeclarations(graph, owners)
    bases: dict[str, str] = {}
    for index, edge in enumerate(graph.edges):
        if edge.kind not in {EdgeKind.INHERITS, EdgeKind.IMPLEMENTS}:
            continue
        bound = _bind_type(edge, graph, declarations)
        graph.edges[index] = bound
        if edge.kind == EdgeKind.INHERITS and bound.target_id in graph.nodes:
            bases[edge.source_id] = bound.target_id
    for index, edge in enumerate(graph.edges):
        if edge.kind == EdgeKind.CALLS:
            graph.edges[index] = _bind_call(edge, graph, declarations, bases)


def _bind_type(edge: CodeEdge, graph: CodeGraph, declarations: PhpDeclarations) -> CodeEdge:
    symbol = dict(edge.attributes).get("php_type_target")
    if not isinstance(symbol, str):
        return edge
    candidates = declarations.classes.get(php_key(symbol), [])
    interface = (
        edge.kind == EdgeKind.IMPLEMENTS or graph.nodes[edge.source_id].kind == NodeKind.INTERFACE
    )
    expected = NodeKind.INTERFACE if interface else NodeKind.CLASS
    # Conditional declarations of one nominal type within one file share an ID.
    # That suffices for the type relationship, but not for choosing a method.
    if len(candidates) == 1 and graph.nodes[candidates[0]].kind == expected:
        return replace(edge, target_id=candidates[0], confidence=EdgeConfidence.INFERRED)
    return _unresolved(edge, graph, symbol, ambiguous=bool(candidates))


def _bind_call(
    edge: CodeEdge, graph: CodeGraph, declarations: PhpDeclarations, bases: dict[str, str]
) -> CodeEdge:
    attributes = dict(edge.attributes)
    symbol = attributes.get("php_static_target") or attributes.get("php_parent_target")
    local = attributes.get("php_self_target")
    if isinstance(local, str):
        symbol = local
    if isinstance(symbol, str):
        if local:
            scope, _ = _caller_scope(edge.source_id, graph, declarations)
            method = php_key(symbol).rsplit(".", 1)[-1]
            candidates = declarations.methods.get((scope or "", method), [])
        else:
            candidates = declarations.scoped_methods(symbol)
        if declarations.unique(candidates) and not _callable_method(
            edge, graph, declarations, bases, candidates[0]
        ):
            candidates = []
    else:
        symbol = attributes.get("php_function_target")
        if not isinstance(symbol, str):
            return edge
        candidates = declarations.functions.get(php_key(symbol), [])
        if not candidates and attributes.get("php_global_fallback"):
            symbol = symbol.rsplit(".", 1)[-1]
            candidates = declarations.functions.get(php_key(symbol), [])
    if declarations.unique(candidates):
        source = graph.nodes[edge.source_id]
        target = graph.nodes[candidates[0]]
        confidence = (
            EdgeConfidence.CERTAIN
            if (target.kind == NodeKind.FUNCTION or "php_self_target" in attributes)
            and source.location.file_path == target.location.file_path
            else EdgeConfidence.INFERRED
        )
        return replace(edge, target_id=target.id, confidence=confidence)
    return _unresolved(edge, graph, symbol, ambiguous=bool(candidates))


def _caller_scope(
    caller: str, graph: CodeGraph, declarations: PhpDeclarations
) -> tuple[str | None, bool]:
    """Closures retain class scope. Static closures break the instance chain."""
    instance = True
    while caller in graph.nodes:
        unit = graph.nodes[caller]
        attrs = dict(unit.attributes)
        instance = instance and not attrs.get("php_static")
        if unit.kind == NodeKind.METHOD:
            return declarations.owners.get(caller), instance
        if not attrs.get("php_closure"):
            break
        caller = declarations.owners.get(caller, "")
    return None, False


def _callable_method(
    edge: CodeEdge,
    graph: CodeGraph,
    declarations: PhpDeclarations,
    bases: dict[str, str],
    target: str,
) -> bool:
    unit = graph.nodes[target]
    owner = declarations.owners[target]
    attrs = dict(unit.attributes)
    receiver = dict(edge.attributes)
    scope, instance = _caller_scope(edge.source_id, graph, declarations)
    local = scope == owner
    parent = scope is not None and bases.get(scope) == owner
    if owner in declarations.duplicates:
        # A lexical self call can still identify a method in the same class body.
        body = graph.nodes[owner].location
        for location in (edge.location, unit.location):
            if location is None or not (
                (body.start_line, body.start_col or 0)
                <= (location.start_line, location.start_col or 0)
                < (body.end_line, body.end_col or 0)
            ):
                return False
    if attrs.get("php_abstract") or (
        graph.nodes[owner].kind != NodeKind.CLASS and not ("php_self_target" in receiver and local)
    ):
        return False
    if ("php_parent_target" in receiver and not parent) or (
        "php_self_target" in receiver and not local
    ):
        return False
    if not attrs.get("php_static") and not (instance and (local or parent)):
        return False
    visibility = attrs.get("php_visibility")
    return local or visibility == "public" or (parent and visibility == "protected")


def _unresolved(edge: CodeEdge, graph: CodeGraph, symbol: str, *, ambiguous: bool) -> CodeEdge:
    module = edge.source_id.split(":", 1)[0]
    unresolved = f"{module}:{symbol}"
    collision = unresolved in graph.nodes
    if collision:
        # A same-file spelling can coincide with an ambiguous or non-callable node.
        unresolved = f"{module}:$unresolved.{symbol}"
    uncertain = collision or ambiguous or "php_function_target" not in dict(edge.attributes)
    return replace(
        edge,
        target_id=unresolved,
        confidence=EdgeConfidence.UNCERTAIN if uncertain else edge.confidence,
    )
