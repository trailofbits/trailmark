"""Lexical facts that complement exception events and located call edges."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace

from tree_sitter import Node

from trailmark.models.error_trace import (
    FORMAL_LANGUAGES,
    RESULT_LANGUAGES,
    SCHEMA_LANGUAGES,
    Diagnostic,
    ErrorEvidence,
    HandlerExit,
    trace_language,
)
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeOrigin
from trailmark.parsers._binding_index import syntax_nodes
from trailmark.parsers._common import make_location, node_text
from trailmark.parsers._exceptions import _Owners
from trailmark.parsers._php_names import PhpNames

_BLOCKS = frozenset({"catch_clause", "finally_clause"})
_PHP_FUNCTIONS = frozenset(
    {"function_definition", "anonymous_function", "method_declaration", "arrow_function"}
)
_DIAGNOSTICS = {"trigger_error", "user_error"}
_LEVELS = {
    "E_USER_ERROR": 256,
    "E_USER_WARNING": 512,
    "E_USER_NOTICE": 1024,
    "E_USER_DEPRECATED": 16384,
}


def _exit(node: Node, path: str) -> HandlerExit:
    block = make_location(node, path)
    body = node.child_by_field_name("body")
    if not body:
        body = next((c for c in node.named_children if c.type == "block"), None)
    if not body:
        return HandlerExit(block, "unknown", block)
    parameter = next((c for c in node.named_children if c.type == "catch_formal_parameter"), node)
    name = parameter.child_by_field_name("name") if node.type == "catch_clause" else None
    statements = body.named_children if body.type in {"block", "compound_statement"} else [body]
    for stmt in statements:
        if stmt.type in {"comment", "line_comment", "block_comment", "empty_statement"}:
            continue
        current = stmt
        if stmt.type == "expression_statement" and stmt.named_children:
            current = stmt.named_children[0]
        location = make_location(current, path)
        if node.type == "arrow_function" and current.type == "boolean":
            return HandlerExit(
                block, "false" if node_text(current).lower() == "false" else "return", location
            )
        if current.type in {"throw_statement", "throw_expression"}:
            operand = current.named_children[-1] if current.named_children else None
            same = name and operand and node_text(name) == node_text(operand)
            return HandlerExit(block, "rethrow" if same else "throw", location)
        if current.type == "return_statement":
            value = current.named_children[-1] if current.named_children else None
            if value and value.type == "throw_expression":
                return HandlerExit(block, "throw", make_location(value, path))
            if value and node_text(value).lower() == "false":
                return HandlerExit(block, "false", location)
            if (
                node.type in _PHP_FUNCTIONS
                and value
                and node_text(value).lower() not in {"true", "null"}
            ):
                return HandlerExit(block, "unknown", location)
            return HandlerExit(block, "return", location)
        if current.type == "exit_statement":
            return HandlerExit(block, "exit", location)
        if current.type in {
            "method_invocation",
            "function_call_expression",
            "member_call_expression",
            "scoped_call_expression",
            "update_expression",
            "postfix_expression",
            "echo_statement",
        }:
            continue
        if current.type == "assignment_expression":
            lhs = current.child_by_field_name("left")
            if name and lhs and node_text(lhs) == node_text(name):
                return HandlerExit(block, "unknown", location)
            rhs = current.child_by_field_name("right")
            if rhs and rhs.type in {
                "string",
                "encapsed_string",
                "integer",
                "boolean",
                "decimal_integer_literal",
            }:
                continue
        return HandlerExit(block, "unknown", location)
    return HandlerExit(block, "fallthrough", block)


def _args(call: Node) -> dict[str, Node]:
    args = call.child_by_field_name("arguments")
    result = {}
    if args:
        for index, arg in enumerate(c for c in args.named_children if c.type == "argument"):
            label = arg.child_by_field_name("name")
            if arg.named_children:
                result[node_text(label) if label else str(index)] = arg.named_children[-1]
    return result


def _mask(value: Node) -> int | None:
    mask = 0
    for token in node_text(value).split("|"):
        name = token.strip().lstrip("\\")
        if name == "E_ALL":
            return -1
        if name not in _LEVELS:
            return None
        mask |= _LEVELS[name]
    return mask


def _diagnostic(call: Node, path: str, stack: list[Node | None]) -> Diagnostic:
    args = _args(call)
    level = args.get("error_level", args.get("1"))
    severity = node_text(level).lstrip("\\") if level else "E_USER_NOTICE"
    if severity not in _LEVELS:
        severity = "unknown"
    signal = Diagnostic(make_location(call, path), severity)
    if not stack:
        return signal
    registration = stack[-1]
    if registration is None:
        return replace(signal, state="unknown")
    args = _args(registration)
    handler = args.get("callback", args.get("0"))
    mask_expr = args.get("error_levels", args.get("1"))
    mask = _mask(mask_expr) if mask_expr else -1
    signal = replace(signal, registration=make_location(registration, path), state="unknown")
    if not handler or mask is None or severity == "unknown":
        return signal
    if not mask & _LEVELS[severity] or handler.type == "null":
        return replace(signal, state="default")
    if handler.type in {"anonymous_function", "arrow_function"}:
        return replace(signal, callback=make_location(handler, path), state="local")
    if handler.type in {"string", "encapsed_string"} and all(
        c.type == "string_content" for c in handler.named_children
    ):
        return replace(signal, name=node_text(handler)[1:-1], state="local")
    return signal


def _conditional(call: Node) -> bool:
    parent = call.parent
    while parent and parent.type not in _PHP_FUNCTIONS:
        if parent.type not in {
            "expression_statement",
            "compound_statement",
            "program",
            "namespace_definition",
            "finally_clause",
            "try_statement",
        }:
            return True
        parent = parent.parent
    return False


def _php_call(
    call: Node, path: str, names: PhpNames, stack: list[Node | None]
) -> Diagnostic | None:
    from trailmark.parsers.php._callables import acquisition_form

    function = call.child_by_field_name("function")
    if not function or function.type not in {"name", "qualified_name"}:
        return None
    raw = node_text(function)
    resolved, fallback = names.function_name(raw, call)
    name = (raw if fallback else resolved).lower()
    if acquisition_form(call) is not None:
        return None
    if name in _DIAGNOSTICS:
        return _diagnostic(call, path, stack)
    if name in {"set_error_handler", "restore_error_handler"}:
        if _conditional(call):
            stack[:] = [None]
        elif name == "set_error_handler":
            stack.append(call)
        elif stack:
            stack.pop()
    return None


def collect_error_evidence(root: Node, path: str, graph: CodeGraph) -> None:
    """Keep byte-preserving call sites usable even for undecodable operands."""
    try:
        _collect(root, path, graph, trace_language(graph.language))
    except UnicodeDecodeError:
        for key, facts in graph.error_evidence.items():
            if graph.nodes[key].location.file_path == path:
                graph.error_evidence[key] = ErrorEvidence(
                    facts.language, gaps=(*facts.gaps, "undecodable_error_evidence")
                )


def _collect(root: Node, path: str, graph: CodeGraph, language: str) -> None:
    gaps = ("source_parse_errors",) if root.has_error else ()
    imports: list[tuple[str, str]] = []
    if language == "java":
        for declaration in root.named_children:
            if declaration.type == "import_declaration" and not any(
                child.type in {"static", "asterisk"} for child in declaration.children
            ):
                target = next(
                    (
                        child
                        for child in declaration.named_children
                        if child.type == "scoped_identifier"
                    ),
                    None,
                )
                if target:
                    qualified = node_text(target)
                    imports.append((qualified.rsplit(".", 1)[-1], qualified))
    initial = ErrorEvidence(language, imports=tuple(imports), gaps=gaps)
    for unit in graph.nodes.values():
        if unit.location.file_path == path and unit.origin in {
            NodeOrigin.SOURCE,
            NodeOrigin.SYNTHETIC,
        }:
            graph.error_evidence[unit.id] = initial
    if language in FORMAL_LANGUAGES | SCHEMA_LANGUAGES | {"sql", "lean", "rego"}:
        from trailmark.parsers._other_errors import collect_other_errors

        collect_other_errors(root, path, graph)
        return
    if language == "go":
        from trailmark.parsers.go._errors import collect_go_errors

        collect_go_errors(root, path, graph)
        return
    from trailmark.parsers._runtime_errors import collect_signals

    collect_signals(root, path, graph)
    if language not in {"java", "php"}:
        from trailmark.parsers._structured_errors import collect_structured_errors

        collect_structured_errors(root, path, graph)
        if language in {"bash", "c", "cpp", "objc"}:
            from trailmark.parsers._runtime_errors import collect_status_errors

            collect_status_errors(root, path, graph)
        elif language in RESULT_LANGUAGES:
            from trailmark.parsers._error_values import collect_error_values

            collect_error_values(root, path, graph)
        if language in {"python", "javascript", "typescript", "rust", "dart", "c_sharp", "vb"}:
            from trailmark.parsers._runtime_errors import collect_execution

            collect_execution(root, path, graph)
        return
    owners = _Owners(graph, path)
    names = PhpNames(root) if language == "php" else None
    types = (
        _BLOCKS | _PHP_FUNCTIONS | {"function_call_expression", "throw_expression"}
        if names
        else _BLOCKS
    )
    exits: dict[str, list[HandlerExit]] = defaultdict(list)
    diagnostics: dict[str, list[Diagnostic]] = defaultdict(list)
    stacks: dict[str, list[Node | None]] = defaultdict(list)
    for node in syntax_nodes(root, types):
        owner = owners.owner(node)
        if not owner:
            continue
        key = owner.id
        if names:
            scope = names.at(node)
            facts = graph.error_evidence[key]
            if scope.name or scope.classes:
                graph.error_evidence[key] = replace(
                    facts,
                    namespace=scope.name,
                    imports=tuple(
                        (alias, entry[1])
                        for alias, entry in scope.classes.items()
                        if entry[0] <= node.start_byte
                    ),
                )
        if node.type in _BLOCKS or node.type in _PHP_FUNCTIONS:
            exits[key].append(_exit(node, path))
        elif names and node.type == "function_call_expression":
            signal = _php_call(node, path, names, stacks[key])
            if signal:
                diagnostics[key].append(signal)
    for key in exits.keys() | diagnostics.keys():
        graph.error_evidence[key] = replace(
            graph.error_evidence[key], exits=tuple(exits[key]), diagnostics=tuple(diagnostics[key])
        )
