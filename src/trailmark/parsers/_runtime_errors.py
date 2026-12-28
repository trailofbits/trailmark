"""Source evidence for status codes and calls whose execution can be suspended."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace

from tree_sitter import Node

from trailmark.models.edges import EdgeConfidence
from trailmark.models.error_trace import ErrorReturn, ErrorSignal, ResultUse
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind, SourceLocation
from trailmark.parsers._binding_index import syntax_nodes
from trailmark.parsers._common import make_location, node_text
from trailmark.parsers._exceptions import _Owners

_SIGNALS = {
    "python": frozenset({"assert_statement"}),
    "java": frozenset({"assert_statement"}),
    "php": frozenset({"exit_statement", "function_call_expression"}),
    "javascript": frozenset({"call_expression"}),
    "typescript": frozenset({"call_expression"}),
    "zig": frozenset({"builtin_function"}),
}


def _signal(node: Node, path: str, language: str) -> ErrorSignal | None:
    loc = make_location(node, path)
    if node.type == "assert_statement":
        return ErrorSignal(loc, "assert", node_text(node), error_type="AssertionError")
    if node.type == "exit_statement":
        return ErrorSignal(loc, "terminate", node_text(node))
    if node.type == "builtin_function":
        if node.named_children and node.named_children[0].text == b"@panic":
            return ErrorSignal(loc, "terminate", node_text(node))
        return None
    callee = node.child_by_field_name("function")
    if not callee:
        return None
    if language == "php" and node_text(callee).lower() in {"die", "exit"}:
        from trailmark.parsers.php._callables import acquisition_form

        if acquisition_form(node) is None:
            return ErrorSignal(
                loc, "terminate", node_text(node), confidence=EdgeConfidence.UNCERTAIN
            )
    if language in {"javascript", "typescript"} and callee.text == b"Promise.reject":
        parent = node.parent
        if parent and parent.type == "await_expression":
            return ErrorSignal(loc, "throw", node_text(node), confidence=EdgeConfidence.UNCERTAIN)
        returned = parent and parent.type in {"return_statement", "arrow_function"}
        return ErrorSignal(
            loc,
            "reject",
            node_text(node),
            None if returned else "async_boundary",
            EdgeConfidence.UNCERTAIN,
        )
    return None


def collect_signals(root: Node, path: str, graph: CodeGraph) -> None:
    """Keep assertion, termination and rejection candidates separate from throw syntax."""
    types = _SIGNALS.get(graph.language)
    if not types:
        return
    owners = None
    signals: dict[str, list[ErrorSignal]] = defaultdict(list)
    for node in syntax_nodes(root, types):
        signal = _signal(node, path, graph.language)
        if signal:
            owners = owners or _Owners(graph, path)
            unit = owners.owner(node)
            if unit and unit.id in graph.error_evidence:
                signals[unit.id].append(signal)
    for key, items in signals.items():
        facts = graph.error_evidence[key]
        graph.error_evidence[key] = replace(facts, signals=tuple(items))


def _shell_use(node: Node, path: str) -> ResultUse | None:
    parent = node.parent
    loc = make_location(node, path)
    if not parent:
        return None
    if (
        (parent.type == "list" and node == parent.named_children[0])
        or parent.type == "negated_command"
        or node in parent.children_by_field_name("condition")
    ):
        return ResultUse(loc, 0, "tested", loc)
    if parent.type in {"compound_statement", "program"} and node == parent.named_children[-1]:
        return ResultUse(loc, 0, "forward", loc, output=0)
    return None


def _c_use(node: Node, path: str) -> ResultUse | None:
    loc = make_location(node, path)
    parent = node.parent
    while parent and parent.type == "parenthesized_expression":
        node, parent = parent, parent.parent
    if not parent:
        return None
    at = make_location(parent, path)
    if parent.type == "return_statement":
        return ResultUse(loc, 0, "forward", at, output=0)
    if parent.type == "expression_statement":
        return ResultUse(loc, 0, "discard", at)
    if (
        (
            parent.type == "binary_expression"
            and any(c.type in {"==", "!=", "<", ">", "<=", ">="} for c in parent.children)
        )
        or (parent.type == "unary_expression" and parent.children[0].type == "!")
        or (parent.child_by_field_name("condition") == node)
    ):
        return ResultUse(loc, 0, "tested", at, expression=node_text(parent))
    return None


def collect_status_errors(root: Node, path: str, graph: CodeGraph) -> None:
    """Restrict status candidates to explicit sentinels and literal shell failures."""
    owners = _Owners(graph, path)
    returns: dict[str, list[ErrorReturn]] = defaultdict(list)
    uses: dict[str, list[ResultUse]] = defaultdict(list)
    signals: dict[str, list[ErrorSignal]] = defaultdict(list)
    shell = graph.language == "bash"
    types = {"command"} if shell else {"return_statement", "call_expression"}
    for node in syntax_nodes(root, frozenset(types)):
        unit = owners.owner(node)
        if not unit or unit.id not in graph.error_evidence:
            continue
        key = unit.id
        loc = make_location(node, path)
        if node.type == "return_statement":
            if len(node.named_children) == 1:
                value = node_text(node.named_children[0])
                if value in {"NULL", "nullptr", "nil", "-1", "EOF", "EXIT_FAILURE"}:
                    returns[key].append(ErrorReturn(loc, 0, value))
            continue
        use = _shell_use(node, path) if shell else _c_use(node, path)
        if use:
            uses[key].append(use)
        if shell:
            parts = [node_text(c) for c in node.named_children]
            if len(parts) == 2 and parts[0] == "return":
                if (
                    parts[1].isascii()
                    and parts[1].isdigit()
                    and len(parts[1]) <= 3
                    and int(parts[1]) % 256
                ):
                    returns[key].append(ErrorReturn(loc, 0, parts[1]))
            elif parts == ["false"]:
                if use and use.action == "forward":
                    returns[key].append(ErrorReturn(loc, 0, "false"))
                else:
                    signals[key].append(
                        ErrorSignal(
                            loc,
                            "failed_status",
                            "false",
                            "tested" if use else "unknown_result_use",
                            EdgeConfidence.UNCERTAIN,
                        )
                    )
    for key in returns.keys() | uses.keys() | signals.keys():
        facts = graph.error_evidence[key]
        gaps = facts.gaps
        if returns[key] and not shell:
            gaps += ("status_convention_unknown",)
        graph.error_evidence[key] = replace(
            facts,
            returns=tuple(returns[key]),
            uses=tuple(uses[key]),
            signals=tuple(signals[key]),
            gaps=gaps,
        )


def collect_execution(root: Node, path: str, graph: CodeGraph) -> None:
    """Only a directly awaited invocation crosses a known async boundary."""
    tokens = syntax_nodes(
        root,
        frozenset(
            {
                "await",
                "await_expression",
                "yield",
                "generator_function",
                "generator_function_declaration",
                *({"modifier"} if graph.language == "vb" else set()),
            }
        ),
        tokens=frozenset({"async", "Async"}),
    )
    if not tokens:
        return
    owners = _Owners(graph, path)
    awaited: dict[str, list[SourceLocation]] = defaultdict(list)
    for node in tokens:
        if node.type == "modifier" and node_text(node).lower() != "async":
            continue
        unit = owners.owner(node)
        if not unit or unit.id not in graph.error_evidence:
            continue
        key = unit.id
        if node.type in {"await", "await_expression"}:
            if not node.named_children:
                continue
            operand = node.named_children[0]
            while operand.type == "parenthesized_expression" and operand.named_children:
                operand = operand.named_children[0]
            if graph.language == "dart":
                # Dart calls are represented by their argument selector.
                operand = node.named_children[-1]
            awaited[key].append(make_location(operand, path))
        elif unit.kind in {NodeKind.FUNCTION, NodeKind.METHOD}:
            facts = graph.error_evidence[key]
            if node.type in {"async", "Async", "modifier"}:
                if not node.parent or node.parent.type in {
                    "async_block",
                    "for_statement",
                    "with_statement",
                    "for_in_clause",
                }:
                    continue
                if facts.execution != "generator":
                    graph.error_evidence[key] = replace(facts, execution="async")
            else:
                graph.error_evidence[key] = replace(facts, execution="generator")
    for key, locations in awaited.items():
        graph.error_evidence[key] = replace(graph.error_evidence[key], awaited=tuple(locations))
