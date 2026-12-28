"""Collect positional error returns and simple uses of call results before linking."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace

from tree_sitter import Node

from trailmark.models.error_trace import ErrorReturn, HandlerExit, ResultUse
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind
from trailmark.parsers._binding_index import lexical_declaration, syntax_nodes
from trailmark.parsers._common import make_location, node_text
from trailmark.parsers._walk import walk_owned

_FUNCTIONS = frozenset({"function_declaration", "method_declaration", "func_literal"})
_ASSIGN = {"short_var_declaration", "assignment_statement"}
_CONTROL = {
    "for_statement",
    "expression_switch_statement",
    "type_switch_statement",
    "select_statement",
    "goto_statement",
    "labeled_statement",
}


def _items(node: Node | None) -> list[Node]:
    return [c for c in node.named_children if c.type != "comment"] if node else []


def _results(declaration: Node) -> dict[int, str]:
    result = declaration.child_by_field_name("result")
    if not result:
        return {}
    if result.type != "parameter_list":
        return {0: ""} if node_text(result) == "error" else {}
    slots = {}
    offset = 0
    for field in _items(result):
        names = [node_text(n) for n in field.children_by_field_name("name")] or [""]
        kind = field.child_by_field_name("type")
        if kind and node_text(kind) == "error":
            slots.update(enumerate(names, offset))
        offset += len(names)
    return slots


def _returned(node: Node) -> list[Node]:
    return _items(next((n for n in node.named_children if n.type == "expression_list"), None))


def _wrapper(expr: Node, operand: str | Node, fmt: str | None) -> bool:
    if expr.type != "call_expression" or not fmt:
        return False
    target = expr.child_by_field_name("function")
    args = _items(expr.child_by_field_name("arguments"))
    if not target or node_text(target) != f"{fmt}.Errorf" or len(args) < 2:
        return False
    if (
        lexical_declaration(
            target,
            fmt,
            scopes=_FUNCTIONS | {"block", "if_statement", "for_statement", "expression_case"},
            declarations=(
                ("parameter_declaration", "name"),
                ("short_var_declaration", "left"),
                ("var_spec", "name"),
                ("range_clause", "left"),
            ),
        )
        is not None
    ):
        return False
    if args[0].type not in {"interpreted_string_literal", "raw_string_literal"}:
        return False
    # Only simple, sequential format arguments. Indexed verbs and widths need a formatter.
    parts = node_text(args[0]).replace("%%", "").split("%")[1:]
    if len(parts) != len(args) - 1 or any(not p or not p[0].isalpha() for p in parts):
        return False
    return any(
        p.startswith("w")
        and (arg == operand if isinstance(operand, Node) else node_text(arg) == operand)
        for p, arg in zip(parts, args[1:], strict=True)
    )


def _return_use(
    base: ResultUse, stmt: Node, slots: dict[int, str], name: str, fmt: str | None
) -> ResultUse:
    values = _returned(stmt)
    site = make_location(stmt, base.call.file_path)
    for index, result in slots.items():
        if not values and result == name:
            return replace(base, action="forward", output=index, location=site, expression=name)
        if index >= len(values):
            continue
        value = values[index]
        if node_text(value) == name or _wrapper(value, name, fmt):
            return replace(
                base,
                action="forward" if node_text(value) == name else "wrap",
                output=index,
                location=site,
                expression=node_text(value),
            )
    if any(_mentions(value, name) for value in values):
        return replace(base, location=site)
    if base.check:
        # Only follow an unambiguous replacement into another frame.
        if len(slots) == 1:
            out = next(iter(slots))
            if out < len(values) and values[out].type != "nil":
                return replace(
                    base,
                    action="replace",
                    output=out,
                    location=site,
                    expression=node_text(values[out]),
                )
        return replace(base, action="consume", location=site)
    return replace(base, location=site)


def _mentions(node: Node, name: str) -> bool:
    return any(n.type == "identifier" and node_text(n) == name for n in walk_owned(node))


def _non_nil_branch(statement: Node, name: str) -> tuple[bool, Node | None]:
    condition = statement.child_by_field_name("condition")
    if not condition or condition.type != "binary_expression":
        return False, None
    op = condition.child_by_field_name("operator")
    if not op or node_text(op) not in {"==", "!="}:
        return False, None
    if {node_text(n) for n in _items(condition)} != {name, "nil"}:
        return False, None
    return True, statement.child_by_field_name(
        "consequence" if node_text(op) == "!=" else "alternative"
    )


def _local(
    base: ResultUse, statement: Node, name: str, slots: dict[int, str], fmt: str | None
) -> ResultUse:
    """Follow the non-nil path in the same lexical block. Stop on ambiguous writes."""
    parent = statement.parent
    short = parent is not None and parent.type == "if_statement"
    current = parent if short else statement.next_named_sibling
    pending: list[Node] = []
    # Keep collection bounded even for very long blocks of independent assignments.
    for _ in range(64):
        if current is None:
            if not pending:
                return base
            current = pending.pop()
        if current.type == "return_statement":
            return _return_use(base, current, slots, name, fmt)
        if current.type == "if_statement":
            matches, branch = _non_nil_branch(current, name)
            init = current.child_by_field_name("initializer")
            if not matches or (init and init != statement and _mentions(init, name)):
                return base
            base = replace(base, check=make_location(current, base.call.file_path))
            after = None if short and current == parent else current.next_named_sibling
            if after:
                pending.append(after)
            if branch and branch.type != "block":
                return base
            body = _items(branch)
            statements = _items(body[0]) if body and body[0].type == "statement_list" else body
            current = statements[0] if statements else None
            continue
        if current.type in _CONTROL or _mentions(current, name):
            return replace(base, location=make_location(current, base.call.file_path))
        current = current.next_named_sibling
    return base


def _uses(call: Node, path: str, slots: dict[int, str], fmt: str | None) -> Iterator[ResultUse]:
    location = make_location(call, path)
    base = ResultUse(location, None, "unknown", location)
    parent = call.parent
    if not parent:
        return
    if parent.type in {"go_statement", "defer_statement", "expression_statement"}:
        if parent.type == "go_statement":
            yield replace(base, action="go")
        elif parent.type == "defer_statement":
            yield replace(base, action="defer")
        else:
            yield replace(base, action="discard")
        return
    statement = parent.parent
    if parent.type == "argument_list" and statement and _wrapper(statement, call, fmt):
        values = statement.parent
        ret = values.parent if values else None
        if ret and ret.type == "return_statement":
            output = _returned(ret).index(statement)
            if output in slots:
                yield ResultUse(
                    location,
                    0,
                    "wrap",
                    make_location(ret, path),
                    output,
                    expression=node_text(statement),
                )
        return
    if parent.type != "expression_list" or not statement:
        return
    values = _items(parent)
    if statement.type == "return_statement":
        for index in slots:
            if len(values) == 1 or (index < len(values) and values[index] == call):
                yield replace(
                    base,
                    index=index if len(values) == 1 else 0,
                    action="forward",
                    output=index,
                    location=make_location(statement, path),
                )
    elif statement.type == "var_spec" or (
        statement.type in _ASSIGN and statement.child_by_field_name("right") == parent
    ):
        if statement.type == "var_spec":
            names = statement.children_by_field_name("name")
            if not statement.parent or statement.parent.type != "var_declaration":
                return
            statement = statement.parent
        else:
            names = _items(statement.child_by_field_name("left"))
        for index, target in enumerate(names):
            if len(values) > 1 and (index >= len(values) or values[index] != call):
                continue
            use = replace(
                base, index=index if len(values) == 1 else 0, expression=node_text(target)
            )
            if node_text(target) == "_":
                yield replace(use, action="discard")
            elif target.type == "identifier":
                yield _local(use, statement, node_text(target), slots, fmt)


def _recovery(statement: Node, path: str) -> HandlerExit | None:
    """Only a direct recover in the deferred function can intercept the panic."""
    if not statement.named_children:
        return None
    literal = statement.named_children[0].child_by_field_name("function")
    if not literal or literal.type != "func_literal":
        return None
    for call in walk_owned(literal, boundaries=_FUNCTIONS):
        if call.type != "call_expression":
            continue
        function = call.child_by_field_name("function")
        args = call.child_by_field_name("arguments")
        if function and function.text == b"recover" and args and not _items(args):
            return HandlerExit(make_location(statement, path), "recover", make_location(call, path))
    return None


def collect_go_errors(root: Node, path: str, graph: CodeGraph) -> None:
    owners = {
        unit.location: unit.id
        for unit in graph.nodes.values()
        if unit.kind in {NodeKind.FUNCTION, NodeKind.METHOD}
    }
    fmt = None
    for spec in syntax_nodes(root, frozenset({"import_spec"})):
        target = spec.child_by_field_name("path")
        if target and node_text(target).strip('"`') == "fmt":
            alias = spec.child_by_field_name("name")
            fmt = node_text(alias) if alias else "fmt"
    shadowed = any(
        node_text(name) == "error"
        for decl in root.named_children
        if decl.type == "type_declaration"
        for spec in decl.named_children
        for name in spec.children_by_field_name("name")
    )
    for decl in syntax_nodes(root, _FUNCTIONS):
        owner = owners.get(make_location(decl, path))
        body = decl.child_by_field_name("body")
        if not owner or not body:
            continue
        slots = _results(decl)
        facts = graph.error_evidence[owner]
        parameters = decl.child_by_field_name("type_parameters")
        if slots and (shadowed or (parameters and _mentions(parameters, "error"))):
            graph.error_evidence[owner] = replace(facts, gaps=(*facts.gaps, "shadowed_error_type"))
            continue
        returns = []
        uses = []
        exits = []
        deferred = False
        for node in walk_owned(body, boundaries=_FUNCTIONS):
            if node.type == "call_expression":
                uses.extend(_uses(node, path, slots, fmt))
            elif node.type == "defer_statement":
                deferred = True
                if recovery := _recovery(node, path):
                    exits.append(recovery)
            elif node.type == "return_statement":
                values = _returned(node)
                for index, name in slots.items():
                    value = values[index] if index < len(values) else None
                    if value is not None and value.type == "nil":
                        continue
                    expr = (
                        node_text(value)
                        if value
                        else (node_text(values[0]) if len(values) == 1 else name)
                    )
                    if expr:
                        returns.append(ErrorReturn(make_location(node, path), index, expr))
        gaps = facts.gaps
        if deferred and any(slots.values()):
            gaps += ("deferred_result_write_unknown",)
        graph.error_evidence[owner] = replace(
            facts, returns=tuple(returns), uses=tuple(uses), gaps=gaps, exits=tuple(exits)
        )
