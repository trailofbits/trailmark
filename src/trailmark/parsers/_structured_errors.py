"""Complete lexical handler evidence while the parse tree is still available.

Exception events already identify owners, operands and most try bodies. Only
inspect nodes that have such an event. Never attribute a nested declaration's
throws or exits to its enclosing handler.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from typing import Literal

from tree_sitter import Node

from trailmark.models.error_trace import HandlerExit
from trailmark.models.exceptions import ExceptionEvent, ExceptionEventKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import SourceLocation
from trailmark.parsers._binding_index import syntax_nodes
from trailmark.parsers._common import make_location, node_text
from trailmark.parsers._exceptions import _python_handler_parts, _span

_CLAUSES = frozenset(
    {
        "except_clause",
        "catch_clause",
        "catch_block",
        "finally_clause",
        "finally_block",
        "try_after",
        "catch_expr",
        "eval_expression",
        "rescue",
        "ensure",
        "on_clause",
        "catch",
    }
)
_BLOCKS = frozenset(
    {
        "block",
        "compound_statement",
        "statement_block",
        "block_statement",
        "statements",
        "then",
        "clause_body",
    }
)
_SIMPLE = frozenset(
    {
        "pass_statement",
        "empty_statement",
        "call_expression",
        "call",
        "call_statement",
        "invocation_expression",
        "static_call_expression",
        "function_application",
        "pipeline",
        "atom",
        "var",
        "identifier",
        "simple_identifier",
        "nil",
        "nothing",
        "integer",
        "string",
    }
)
_WRAPPERS = frozenset({"statement", "expression_statement", "remote"})
_RETURNS = frozenset({"control_transfer_statement", "jump_expression", "flow_control_statement"})
_COMMENTS = frozenset({"comment", "line_comment", "block_comment"})


def _region(node: Node, path: str) -> SourceLocation | None:
    """Recover the span of ungrouped statements in Ruby, VB and Erlang."""
    if node.type == "eval_expression":
        body = next((c for c in node.named_children if c.type == "block"), None)
        return make_location(body, path) if body else None
    if node.type == "catch_expr":
        body = node.child_by_field_name("expr")
        return make_location(body, path) if body else None
    parent = node.parent
    if not parent:
        return None
    if parent.type == "try_expr":
        statements = parent.children_by_field_name("exprs")
    else:
        statements = []
        for child in parent.named_children:
            if child.type in _CLAUSES or child.type == "else":
                break
            statements.append(child)
    return _span(statements[0], statements[-1], path) if statements else None


def _extra_body(node: Node, path: str) -> SourceLocation | None:
    """Bodies outside the catch header that unwind through the same finally."""
    if node.type in {"catch_clause", "type_identifier"}:
        following = node.next_named_sibling
        if following and following.type == "block":  # Dart
            return make_location(following, path)
    if node.type in {"ensure", "finally_clause", "try_after"} and node.parent:
        # Exceptions in else / Erlang 'of' skip the handlers but run the cleanup.
        parts = [
            c for c in node.parent.named_children if c.type in {"else", "else_clause", "cr_clause"}
        ]
        if parts:
            return _span(parts[0], parts[-1], path)
    return None


def _match(
    node: Node, language: str, event: ExceptionEvent
) -> Literal["typed", "all", "filtered", "unknown"]:
    if event.kind == ExceptionEventKind.CLEANUP:
        return "typed"
    if node.has_error:
        return "unknown"
    if node.type in {"catch_expr", "eval_expression"}:
        return "all"
    if language in {"javascript", "typescript", "julia", "func", "tact"}:
        return "all"
    if language == "python" and _python_handler_parts(node).is_group:
        # A partially handled ExceptionGroup can still escape.
        return "unknown"
    if language in {"c_sharp", "vb"} and (
        node.child_by_field_name("filter")
        or any(c.type == "catch_filter_clause" for c in node.named_children)
    ):
        return "filtered"
    if language == "erlang":
        pattern = node.child_by_field_name("pat")
        if not pattern or pattern.type != "var" or node.child_by_field_name("guard"):
            return "filtered"
        return "all" if any(t.name == "_:" for t in event.types) else "typed"
    if language == "swift":
        return "unknown" if node.child_by_field_name("error") else "all"
    if language == "powershell":
        return "unknown" if any(c.type == "catch_type_list" for c in node.named_children) else "all"
    if language == "objc":
        declaration = next((c for c in node.named_children if c.type == "type_name"), None)
        if declaration and node_text(declaration).split()[:1] == ["id"]:
            return "all"
    if language in {"cpp", "objc"}:
        params = node.child_by_field_name("parameters") or node
        return "all" if any(c.type == "..." for c in params.children) else "typed"
    if language in {"ruby", "kotlin"}:
        return "typed"
    return "typed" if event.types else "all"


def _binding(node: Node, language: str) -> str | None:
    """Identify direct throws of the caught object, including Swift's implicit error."""
    if language == "swift" and node.type == "catch_block" and not node.child_by_field_name("error"):
        return "error"
    if language == "kotlin":
        name = next((c for c in node.named_children if c.type == "simple_identifier"), None)
    elif language == "python":
        name = _python_handler_parts(node).alias
    elif language == "c_sharp":
        decl = next((c for c in node.named_children if c.type == "catch_declaration"), None)
        name = decl.child_by_field_name("name") if decl else None
    elif language == "dart":
        params = next((c for c in node.named_children if c.type == "catch_parameters"), None)
        name = params.named_child(0) if params else None
    elif language == "vb":
        name = node.child_by_field_name("exception")
    else:
        name = node.child_by_field_name("parameter")
    return node_text(name) if name else None


def _statements(node: Node, language: str) -> list[Node]:
    if node.type in {"catch_expr", "eval_expression"}:
        # These constructs turn an exception into a value without a callback.
        return []
    if language == "func":
        start = next((c for c in reversed(node.children) if c.type == "{"), None)
        return [c for c in node.named_children if start and c.start_byte > start.start_byte]
    if language == "vb":
        return [c for c in node.named_children if c.type == "statement"]
    if node.type in {"ensure", "try_after"}:
        return node.named_children
    if language == "dart" and node.type in {"catch_clause", "type_identifier"}:
        body = node.next_named_sibling
    else:
        body = next((c for c in node.named_children if c.type in _BLOCKS), None)
    if body and language == "powershell":
        body = body.child_by_field_name("statement_list")
    return body.named_children if body else []


def _exit(
    node: Node,
    event: ExceptionEvent,
    language: str,
    raises: dict[SourceLocation, ExceptionEvent],
) -> HandlerExit:
    path = event.location.file_path
    end = HandlerExit(
        event.location,
        "fallthrough",
        event.location,
        protected_region=None if event.protected_region else _region(node, path),
        body=_extra_body(node, path),
        match=_match(node, language, event),
    )
    if node.has_error:
        return replace(end, action="unknown")
    binding = _binding(node, language)
    for statement in _statements(node, language):
        current = statement
        while current.type in _WRAPPERS and current.named_children:
            current = current.child_by_field_name("fun") or current.named_children[0]
        if current.type in _COMMENTS:
            continue
        location = make_location(current, path)
        raised = raises.get(location)
        if raised:
            if (
                raised.kind == ExceptionEventKind.RETHROW
                or (binding and raised.expression == binding)
                or (language == "powershell" and raised.expression is None)
            ):
                return replace(end, action="rethrow", location=location)
            # A failed assertion or guarded throw can also fall through.
            if (raised.expression or "").partition("(")[0].strip() in {
                "require",
                "assert",
                "throw_if",
                "throw_unless",
            }:
                return replace(end, action="unknown", location=location)
            return replace(end, action="throw", location=location)
        if current.type in {"return_statement", "return"} or (
            current.type in _RETURNS
            and current.children
            and node_text(current.children[0]).lower() == "return"
        ):
            return replace(end, action="return", location=location)
        if current.type not in _SIMPLE:
            return replace(end, action="unknown", location=location)
    return end


def _location(node: Node, path: str) -> SourceLocation:
    """Use the same spans as reshaped Dart and FunC exception events."""
    if node.type == "type_identifier" and node.prev_sibling and node.next_named_sibling:
        return _span(node.prev_sibling, node.next_named_sibling, path)
    if node.type == "try_statement":
        catch = next((c for c in node.children if c.type == "catch"), None)
        if catch:
            return _span(catch, node, path)
    return make_location(node, path)


def collect_structured_errors(root: Node, path: str, graph: CodeGraph) -> None:
    """Attach exits to the same owners that produced the exception events."""
    clauses: dict[SourceLocation, tuple[str, ExceptionEvent]] = {}
    raises: dict[str, dict[SourceLocation, ExceptionEvent]] = defaultdict(dict)
    for owner, unit in graph.nodes.items():
        if owner not in graph.error_evidence or unit.location.file_path != path:
            continue
        for event in unit.exception_events:
            if event.syntax in _CLAUSES and event.kind in {
                ExceptionEventKind.HANDLER,
                ExceptionEventKind.CLEANUP,
            }:
                clauses[event.location] = owner, event
            elif event.kind in {ExceptionEventKind.RAISE, ExceptionEventKind.RETHROW}:
                raises[owner][event.location] = event
    if not clauses:
        return
    syntax = {"catch": "try_statement", "on_clause": "type_identifier"}
    types = frozenset(syntax.get(e.syntax, e.syntax) for _, e in clauses.values())
    if "except_clause" in types:
        types |= {"except_group_clause"}
    exits: dict[str, list[HandlerExit]] = defaultdict(list)
    for node in syntax_nodes(root, types):
        item = clauses.get(_location(node, path))
        if item:
            owner, event = item
            language = graph.error_evidence[owner].language
            exits[owner].append(_exit(node, event, language, raises[owner]))
    for owner, collected in exits.items():
        facts = graph.error_evidence[owner]
        graph.error_evidence[owner] = replace(facts, exits=(*facts.exits, *collected))
