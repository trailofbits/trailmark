"""Trace explicit failures in Result values and Zig error unions."""

from __future__ import annotations

from dataclasses import replace

from tree_sitter import Node

from trailmark.models.error_trace import RESULT_LANGUAGES, ErrorReturn, ResultUse
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, NodeKind
from trailmark.parsers._binding_index import syntax_nodes
from trailmark.parsers._common import make_location, node_text
from trailmark.parsers._exceptions import _resolved_call_sites
from trailmark.parsers._walk import walk_owned

_FUNCTIONS = frozenset(
    {
        "function_item",
        "function_declaration",
        "function_definition",
        "function",
        "init_declaration",
        "deinit_declaration",
        "closure_expression",
        "lambda_literal",
    }
)
_BOUNDARIES = _FUNCTIONS | {"async_block", "try_block", "lambda_expression"}
_CALLS = {"call_expression", "call"}
_VALUES = _CALLS | {"error_type", "match_pattern", "try_expression"}
_ERR = {"Err", "Result::Err", "std::result::Result::Err", "core::result::Result::Err"}


def _returns_result(unit: CodeUnit, decl: Node, language: str) -> bool:
    if language == "zig":
        result = decl.child_by_field_name("type")
        return result is not None and result.type == "error_union_type"
    # Sway retains the signature in syntax only.
    if unit.return_type:
        name = unit.return_type.name
    elif result := decl.child_by_field_name("return_type"):
        name = node_text(result)
    else:
        return False
    outer = name.partition("<")[0].strip()
    return outer == "Result" or outer.endswith("::Result") or outer == "Swift.Result"


def _next_statement(node: Node) -> Node | None:
    sibling = node.next_named_sibling
    while sibling and sibling.is_extra:
        sibling = sibling.next_named_sibling
    return sibling


def _returned(node: Node, decl: Node) -> bool:
    """Only the value of a return or a tail expression can escape the function."""
    while (parent := node.parent) is not None:
        if parent == decl:
            return node == decl.child_by_field_name("body") or (
                decl.type == "function" and not _next_statement(node)
            )
        if parent.type in {"return_expression", "control_transfer_statement"}:
            return parent.children[0].type == "return"
        if parent.type in {"block", "statements"}:
            if _next_statement(node) or (parent.type == "statements" and node.prev_named_sibling):
                return False
            if parent.type == "block" and parent.parent == decl:
                return True
        elif parent.type == "expression_statement":
            if parent.children[-1].type == ";":
                return False
        elif parent.type == "match_arm":
            if parent.child_by_field_name("value") != node:
                return False
        elif parent.type == "catch_expression":
            if parent.children[-1] != node:
                return False
        elif parent.type in {"if_expression", "match_expression"}:
            if node.type not in {"block", "else_clause", "match_block"}:
                return False
        elif parent.type not in {
            "else_clause",
            "match_block",
            "expression",
            "parenthesized_expression",
            "function_body",
        }:
            return False
        node = parent
    return False


def _failure(node: Node, language: str) -> bool:
    if language == "zig":
        return node.type == "error_type" and any(child.type == "." for child in node.children)
    if language == "aiken":
        return (
            node.type == "match_pattern"
            and bool(node.named_children)
            and node_text(node.named_children[0]) == "Error"
        )
    if node.type != "call_expression" or not node.named_children:
        return False
    target = node.child_by_field_name("function") or node.named_children[0]
    if target.type == "generic_function":
        target = target.child_by_field_name("function") or target
    name = node_text(target)
    if language == "swift":
        return name in {".failure", "Result.failure", "Swift.Result.failure"}
    return name.removeprefix("::") in _ERR


def _swift_try(call: Node, path: str) -> ResultUse | None:
    ancestor = call.parent
    while ancestor and ancestor.type not in _BOUNDARIES:
        if ancestor.type == "try_expression":
            operator = node_text(ancestor.named_children[0])
            if operator in {"try?", "try!"}:
                return ResultUse(
                    make_location(call, path),
                    None,
                    "optional" if operator == "try?" else "forced",
                    make_location(ancestor, path),
                    expression=operator,
                )
            break
        ancestor = ancestor.parent
    return None


def _zig_catch(base: ResultUse, catch: Node, result: bool, decl: Node) -> ResultUse | None:
    """Follow simple fallbacks and explicit transfers out of a catch payload."""
    fallback = catch.children[-1]
    if fallback.type == "block":
        statements = [s for s in fallback.named_children if not s.is_extra]
        if not statements:
            return replace(base, action="consume")
        if len(statements) != 1 or statements[0].type != "expression_statement":
            return None
        fallback = statements[0].children[0]
    if fallback.type == "unreachable":
        return replace(base, action="panic")
    if fallback.type == "return_expression":
        if not fallback.named_children or not result:
            return replace(base, action="consume")
        fallback = fallback.named_children[-1]
    if fallback.type in {"error_type", "identifier"} and result and _returned(fallback, decl):
        if fallback.type == "error_type":
            return replace(base, action="replace", expression=node_text(fallback), output=0)
        payload = next((c for c in catch.named_children if c.type == "payload"), None)
        if (
            payload
            and payload.named_children
            and node_text(payload.named_children[0]) == node_text(fallback)
        ):
            return replace(base, action="forward", expression=node_text(fallback), output=0)
    if fallback.type in {"integer", "float", "boolean", "null", "string", "char"}:
        return replace(base, action="consume")
    return None


def _match(base: ResultUse, match: Node, decl: Node, result: bool) -> ResultUse | None:
    """Recognize plain Err arms. A guard or nested pattern can split the error path."""
    body = match.child_by_field_name("body")
    if not body:
        return None
    for arm in body.named_children:
        if arm.is_extra:
            continue
        pattern = arm.child_by_field_name("pattern")
        value = arm.child_by_field_name("value")
        if not pattern or not value or pattern.named_child_count != 1:
            return None
        variant = pattern.named_children[0]
        name = variant.child_by_field_name("type")
        if not name or variant.type != "tuple_struct_pattern":
            return None
        if node_text(name) not in _ERR:
            continue
        if variant.child_count != 4 or variant.children[2].type not in {"identifier", "_"}:
            return None
        if node_text(variant.children[2]).isupper():
            return None
        check = make_location(pattern, base.call.file_path)
        use = replace(base, check=check, location=make_location(value, base.call.file_path))
        if value.type == "return_expression" and value.named_children:
            value = value.named_children[0]
        if result and _returned(value, decl) and node_text(value) == node_text(pattern):
            return replace(use, action="forward", output=0, expression=node_text(value))
        if value.type in {"unit_expression", "integer_literal", "number", "boolean_literal"}:
            return replace(use, action="consume")
        if value.type == "block" and not value.named_children:
            return replace(use, action="consume")
        return None
    return None


def _immediate_use(binding: Node) -> Node | None:
    """Follow a single local only into the next statement's leading expression."""
    if binding.type == "let_declaration":
        name = binding.child_by_field_name("pattern")
    elif binding.type == "variable_declaration" and binding.children[0].type == "const":
        name = binding.named_child(0)
    else:
        return None
    if not name or name.type != "identifier":
        return None
    node = _next_statement(binding)
    while node and node.type in {
        "expression_statement",
        "return_expression",
        "try_expression",
        "call_expression",
        "field_expression",
        "match_expression",
        "catch_expression",
    }:
        node = node.named_child(0) if node.named_child_count else None
    if node and node.type == "identifier" and node_text(node) == node_text(name):
        return node
    return None


def _escapes(node: Node, decl: Node) -> bool:
    if _returned(node, decl):
        return True
    binding = node.parent
    local = _immediate_use(binding) if binding else None
    return local is not None and _returned(local, decl)


def _use(call: Node, path: str, decl: Node, result: bool, language: str) -> ResultUse | None:
    value = call
    while (parent := value.parent) and (
        parent.type in {"await_expression", "parenthesized_expression"}
        or (parent.type == "try_expression" and language == "swift")
    ):
        value = parent
    if parent and (local := _immediate_use(parent)):
        value, parent = local, local.parent
    if not parent:
        return None
    # The Zig frontend locates calls at their argument list.
    args = call.child_by_field_name("arguments") if language == "zig" else None
    location = make_location(args or call, path)
    base = ResultUse(location, 0, "unknown", make_location(parent, path))
    if (
        language == "zig"
        and parent.type == "catch_expression"
        and parent.named_children[0] == value
    ):
        return _zig_catch(base, parent, result, decl)
    if parent.type == "match_expression" and parent.child_by_field_name("value") == value:
        return _match(base, parent, decl, result)
    if parent.type == "field_expression" and parent.child_by_field_name("value") == value:
        method = parent.child_by_field_name("field")
        outer = parent.parent
        if not method or not outer or outer.type != "call_expression":
            return None
        name = node_text(method)
        base = replace(base, location=make_location(outer, path), expression=name)
        if name in {"unwrap", "expect"}:
            return replace(base, action="panic")
        if name in {"is_err", "is_ok"}:
            return replace(base, action="tested")
        if name in {"unwrap_or", "unwrap_or_default", "ok", "err"}:
            return replace(base, action="consume")
        if name not in {"map_err", "map"} or not outer.parent:
            return None
        value, parent = outer, outer.parent
    if result and (
        (parent.type == "try_expression" and language != "swift") or _returned(value, decl)
    ):
        return replace(
            base,
            action="wrap" if base.expression == "map_err" else "forward",
            output=0,
            location=make_location(parent if parent.type == "try_expression" else value, path),
        )
    if parent.type == "expression_statement" and parent.children[-1].type == ";":
        return replace(base, action="discard")
    if parent.type in {"let_declaration", "property_declaration", "assignment"}:
        target = (
            parent.child_by_field_name("pattern")
            or parent.child_by_field_name("target")
            or parent.child_by_field_name("name")
        )
        if target and node_text(target) == "_":
            return replace(base, action="discard")
    return None


def collect_error_values(root: Node, path: str, graph: CodeGraph) -> None:
    """Preserve per-call uses separately from failure origins in the same owner."""
    language = graph.language
    if language not in RESULT_LANGUAGES or language == "go":
        return
    owners = {
        unit.location: unit
        for unit in graph.nodes.values()
        if unit.kind in {NodeKind.FUNCTION, NodeKind.METHOD}
    }
    resolved = _resolved_call_sites(graph)
    if language == "zig":
        from trailmark.parsers.zig.parser import function_location
    else:
        function_location = make_location
    for decl in syntax_nodes(root, _FUNCTIONS):
        unit = owners.get(function_location(decl, path))
        if not unit:
            continue
        facts = graph.error_evidence[unit.id]
        result = _returns_result(unit, decl, language)
        returns = []
        uses = []
        for node in walk_owned(decl, boundaries=_BOUNDARIES):
            if node.type not in _VALUES:
                continue
            # Rust and Zig already record propagation in exception_events.
            if result and (
                (language in {"cairo", "sway"} and node.type == "try_expression")
                or (
                    _failure(node, language)
                    and _escapes(node, decl)
                    and make_location(node, path) not in resolved
                )
            ):
                returns.append(ErrorReturn(make_location(node, path), 0, node_text(node)))
                continue
            if node.type in _CALLS:
                if use := _use(node, path, decl, result, language):
                    uses.append(use)
                if language == "swift" and (special := _swift_try(node, path)):
                    uses.append(special)
        if returns or uses:
            graph.error_evidence[unit.id] = replace(facts, returns=tuple(returns), uses=tuple(uses))
