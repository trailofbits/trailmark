"""Source-level Verus specifications in parsed verus! blocks."""

from collections.abc import Callable, Iterator

from tree_sitter import Node

from trailmark.models.annotations import AnnotationKind, ContractScope
from trailmark.models.graph import CodeGraph
from trailmark.parsers._binding_index import ScopeIndex
from trailmark.parsers._common import node_text
from trailmark.parsers._contracts import add_contract
from trailmark.parsers._walk import walk_owned
from trailmark.parsers.rust._contract_syntax import (
    VALUE_BINDINGS,
    VALUE_SCOPES,
    attributes,
    path_parts,
    shadowed_callee,
)

_CLAUSES = {
    "requires_clause": AnnotationKind.PRECONDITION,
    "ensures_clause": AnnotationKind.POSTCONDITION,
    "returns_clause": AnnotationKind.POSTCONDITION,
    "recommends_clause": AnnotationKind.RECOMMENDATION,
    "decreases_clause": AnnotationKind.TERMINATION,
    "opens_invariants_clause": AnnotationKind.FRAME,
    "no_unwind_clause": AnnotationKind.EXCEPTIONAL_CONDITION,
    "invariant_clause": AnnotationKind.INVARIANT,
    "invariant_ensures_clause": AnnotationKind.INVARIANT,
    "invariant_except_break_clause": AnnotationKind.INVARIANT,
}
_PROOF = {
    "assert_expression": AnnotationKind.ASSERTION,
    "assert_by_expression": AnnotationKind.ASSERTION,
    "assert_by_block_expression": AnnotationKind.ASSERTION,
    "assert_forall_expression": AnnotationKind.ASSERTION,
    "assume_expression": AnnotationKind.ASSUMPTION,
}
# Inline obligations can contain calls and closure syntax that have no runtime owner.
PROOF_NODES = (
    frozenset(_CLAUSES)
    | frozenset(_PROOF)
    | {"fn_qualifier", "proof_block", "quantifier_expression"}
)
_ITEMS = frozenset(
    {
        "function_item",
        "const_item",
        "static_item",
        "struct_item",
        "enum_item",
        "mod_item",
        "impl_item",
        "trait_item",
        "macro_invocation",
        "macro_definition",
        "verus_block",
    }
)
_BOUNDARIES = _ITEMS | {"closure_expression", "quantifier_expression"} | frozenset(_CLAUSES)
_PROOF_REGIONS = _BOUNDARIES | frozenset(_PROOF) | {"proof_block"}
_PROOF_SCOPES = VALUE_SCOPES | {"quantifier_expression", "assert_forall_expression"}


def verus_item(node: Node) -> bool:
    if node.type == "closure_expression":
        node = _enclosing_function(node)
    return node.parent is not None and node.parent.type == "declaration_with_attrs"


def _enclosing_function(node: Node) -> Node:
    """Include captures in a Verus closure's local binding index."""
    while node.type != "function_item" and node.parent is not None:
        node = node.parent
    return node


def type_invariant(node: Node, source: bytes) -> bool:
    """Only a Verus spec function can declare a type invariant."""
    return (
        verus_item(node)
        and any(c.type == "function_mode" and c.text == b"spec" for c in node.named_children)
        and any(
            attr.path == ("verifier", "type_invariant") and not attr.guards
            for attr in attributes(node, source)
        )
    )


def invariant_target(node: Node, owner: str) -> str | None:
    """Identify a local receiver or a direct, optionally borrowed, type argument."""
    params = node.child_by_field_name("parameters")
    result = node.child_by_field_name("return_type")
    if params is None or result is None or result.text != b"bool":
        return None
    arguments = [p for p in params.named_children if not p.is_extra]
    if len(arguments) != 1:
        return None
    arg = arguments[0]
    if arg.type == "self_parameter":
        return owner.rpartition(".")[0] or None
    typed = arg.child_by_field_name("type")
    while typed is not None and typed.type in {"reference_type", "generic_type"}:
        typed = typed.child_by_field_name("type")
    if typed is None or typed.type != "type_identifier":
        return None
    return f"{owner.partition(':')[0]}:{node_text(typed)}"


def _complete(clause: Node) -> bool:
    if clause.type in {"no_unwind_clause", "opens_invariants_clause"}:
        return True
    # Some lists admit zero expressions, even with a trailing comma.
    first = next((c for c in clause.children[1:] if not c.is_extra), None)
    return first is not None and first.is_named


def _proof_regions(node: Node, source: bytes) -> Iterator[tuple[Node, str]]:
    """Find disjoint proof regions without entering executable closures."""
    for clause in declaration_clauses(node, source):
        yield clause, "contract"
    body = node.child_by_field_name("body")
    if body is None:
        return
    if type_invariant(node, source):
        yield body, "contract"
        return
    for part in walk_owned(body, boundaries=_PROOF_REGIONS, root_is_owner=False):
        if part.type in _CLAUSES:
            yield part, "contract"
        elif part.type in _PROOF or part.type == "proof_block":
            yield part, "proof"


def _proof_heads(region: Node) -> Iterator[Node]:
    # Closures and quantifiers inside a proof belong to the same proof.
    for part in walk_owned(region, boundaries=_ITEMS):
        if part.type != "call_expression":
            continue
        head = part.child_by_field_name("function")
        if head is not None and head.type == "generic_function":
            head = head.child_by_field_name("function")
        if head is not None and head.type in {"identifier", "scoped_identifier"}:
            yield head


def proof_callees(node: Node, source: bytes) -> Iterator[tuple[Node, tuple[str, ...], str]]:
    """Yield direct dependencies once, even for nested proof blocks and assertions."""
    if node.type not in {"function_item", "closure_expression"} or not verus_item(node):
        return
    bindings = None
    for region, context in _proof_regions(node, source):
        if region.has_error or region.text != source[region.start_byte : region.end_byte]:
            continue
        for head in _proof_heads(region):
            path = path_parts(head)
            if len(path) == 1:
                # The file-wide Rust index sees only the outer macro's token tree.
                if bindings is None:
                    bindings = ScopeIndex(_enclosing_function(node), _PROOF_SCOPES, VALUE_BINDINGS)
                if shadowed_callee(head, path[0], bindings):
                    continue
            yield head, path, context


def declaration_clauses(node: Node, source: bytes) -> list[Node]:
    """Only a function's own qualifier describes its declaration."""
    qualifier = next((n for n in node.named_children if n.type == "fn_qualifier"), None)
    if qualifier is None or qualifier.text != source[qualifier.start_byte : qualifier.end_byte]:
        return []
    body = node.child_by_field_name("body")
    if any(n.has_error for n in node.children if n != body):
        return []
    return [c for c in qualifier.named_children if c.type in _CLAUSES and _complete(c)]


def record_clause(
    graph: CodeGraph,
    owner: str,
    clause: Node,
    path: str,
    *,
    guards: tuple[str, ...],
    loop: Node | None = None,
) -> None:
    scope: ContractScope | None = "loop" if loop else None
    keyword = clause.type.removesuffix("_clause")
    add_contract(
        graph,
        owner,
        clause,
        path,
        _CLAUSES[clause.type],
        framework="verus",
        keyword=None if loop is None and keyword in {"requires", "ensures"} else keyword,
        scope=scope,
        enclosing=loop,
        guards=guards,
    )


def body_contracts(
    graph: CodeGraph,
    owner: str,
    body: Node | None,
    path: str,
    source: bytes,
    guards: Callable[[Node], tuple[str, ...]],
) -> None:
    if body is None:
        return
    for node in walk_owned(body, boundaries=_BOUNDARIES, root_is_owner=False):
        if node.type not in _PROOF and node.type not in _CLAUSES:
            continue
        if node.has_error or node.text != source[node.start_byte : node.end_byte]:
            continue
        if node.type in _CLAUSES:
            loop = node.parent
            if (
                loop is not None
                and loop.type in {"while_expression", "for_expression", "loop_expression"}
                and _complete(node)
            ):
                record_clause(graph, owner, node, path, loop=loop, guards=guards(loop))
        else:
            start = next(c for c in node.children if c.type in {"assert", "assume"})
            add_contract(
                graph,
                owner,
                start,
                path,
                _PROOF[node.type],
                framework="verus",
                keyword=start.type,
                scope="body",
                enclosing=body,
                guards=guards(node),
                data=source,
                last=node.children[-1],
            )
