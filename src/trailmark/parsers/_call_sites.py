"""Retain operand syntax while each frontend's tree is available; never infer values."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path
from typing import Literal, NamedTuple

from tree_sitter import Node

from trailmark._source_context import source_path_key
from trailmark.models.constraints import CallArgument, CallSite
from trailmark.models.edges import CodeEdge, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, NodeKind, SourceLocation
from trailmark.parsers._common import first_child_by_type, make_location
from trailmark.parsers._signatures import binding_profile, supports_binding
from trailmark.parsers._solidity_syntax import call_receiver, callee_start
from trailmark.parsers._swift_syntax import (
    swift_arguments_owner,
    swift_receiver,
    swift_start,
    trailing_closures,
)

_LISTS = frozenset(
    {
        "arguments",
        "argument_list",
        "value_arguments",
        "actual_parameters",
        "call_arguments",
        "function_arguments",
        "arg_list",
        "arglist",
        "expression_list",
        "command_elements",
        "expr_args",
        "fn_args",
        "list_expression",
    }
)
_APPLICATIONS = frozenset(
    {
        "application",
        "application_expression",
        "function_application",
        "apply_expression",
        "app",
        "fexpr",
        "suffix_expression",
    }
)
_UNPACKED = frozenset(
    {
        "list_splat",
        "dictionary_splat",
        "spread_element",
        "spread_argument",
        "variadic_unpacking",
        "splat_argument",
        "hash_splat_argument",
        "variadic_argument",
    }
)
_LABELLED = frozenset(
    {"keyword_argument", "named_argument", "value_argument", "argument", "call_argument"}
)
_IMPLICIT = frozenset(
    {
        "masm",
        "func",
        "haskell",
        "lean",
        "fstar",
        "rocq",
        "whyml",
        "tlaplus",
        "tamarin",
        "proverif",
        "r",
        "bash",
        "powershell",
        "perl",
        "ruby",
        "lua",
        "julia",
    }
)


def _normalize_invocation(node: Node) -> Node:
    # A WhyML infix application's function token sits between its two arguments.
    if (
        node.type == "operator"
        and node.parent is not None
        and node.parent.type == "binary_expression"
        and node.parent.child_by_field_name("function") == node
    ):
        return node.parent
    if (
        node.type in _LISTS
        and node.parent is not None
        and node.parent.child_by_field_name("arguments") == node
    ):
        node = node.parent
    while (
        node.parent is not None
        and node.parent.type in _APPLICATIONS
        and node.parent.named_children
        and node.parent.named_children[0] == node
    ):
        node = node.parent
    return node


def _statement_operands(node: Node) -> tuple[Node, list[Node], bool] | None:
    if len(node.named_children) == 1 and node.named_children[0].type in {
        "function_call_expression",
        "call_expression",
        "method_call_expression",
    }:
        _, arguments, known = _operands(node.named_children[0])
        return node, arguments, known
    return None


def _message_operands(node: Node) -> tuple[Node, list[Node], bool]:
    return (
        node,
        [
            child
            for index, child in enumerate(node.children)
            if child.is_named
            and node.field_name_for_child(index) not in {"receiver", "method"}
            and "comment" not in child.type
        ],
        True,
    )


_OPERAND_HANDLERS = {
    "expression_statement": _statement_operands,
    "message_expression": _message_operands,
}


_ARGUMENT_WRAPPERS = frozenset({"call_suffix", "constructor_suffix", "argument_part"})


def _operand_container(node: Node) -> Node | None:
    container = (
        node.child_by_field_name("arguments")
        or node.child_by_field_name("args")
        or node.child_by_field_name("func_arguments")
    )
    if container is not None:
        return container
    container = next((child for child in node.named_children if child.type in _LISTS), None)
    wrappers = [child for child in node.named_children if child.type in _ARGUMENT_WRAPPERS]
    while wrappers and container is None:
        wrapper = wrappers.pop()
        container = next((child for child in wrapper.named_children if child.type in _LISTS), None)
        wrappers.extend(
            child for child in wrapper.named_children if child.type in _ARGUMENT_WRAPPERS
        )
    return container


def _container_operands(node: Node, container: Node) -> list[Node]:
    grouped = node.type in {"function_application", "method_call"} and container.type in {
        "unit_literal",
        "parenthesized_expression",
        "tensor_expression",
    }
    if grouped or container.type in _LISTS:
        return [
            child
            for child in container.named_children
            if "comment" not in child.type and child.type not in {"comma", "command_argument_sep"}
        ]
    return [
        child
        for field in ("arguments", "args", "func_arguments")
        for child in node.children_by_field_name(field)
    ]


def _curried_operands(node: Node) -> list[Node]:
    arguments = []
    while node.type in {"apply", "app"}:
        argument, function = ("arg", "fn") if node.type == "app" else ("argument", "function")
        arguments[0:0] = node.children_by_field_name(argument)
        node = node.children_by_field_name(function)[0]
    return arguments


def _parenthesized_operands(node: Node) -> tuple[Node, list[Node], bool]:
    opening = next((index for index, child in enumerate(node.children) if child.type == "("), None)
    closing = next((index for index, child in enumerate(node.children) if child.type == ")"), None)
    if opening is not None and closing is not None and opening < closing:
        return (
            node,
            [
                child
                for child in node.children[opening + 1 : closing]
                if child.is_named and "comment" not in child.type
            ],
            True,
        )
    return node, [], False


def _direct_operands(node: Node) -> tuple[Node, list[Node], bool]:
    if node.type in {"apply", "app"}:
        return node, _curried_operands(node), True
    arguments = list(node.children_by_field_name("argument"))
    if arguments:
        return node, arguments, True
    return _parenthesized_operands(node)


def _operands(node: Node) -> tuple[Node, list[Node], bool]:
    """Return the invocation, explicit operand nodes, and whether arity is known."""
    node = _normalize_invocation(node)
    handler = _OPERAND_HANDLERS.get(node.type)
    if handler is not None and (result := handler(node)) is not None:
        return result
    invocation = node
    if node.type == "remote":
        node = node.child_by_field_name("fun") or node
    container = _operand_container(node)
    if container is not None:
        return invocation, _container_operands(node, container), True
    return _direct_operands(node)


def _source_text(data: bytes) -> tuple[str, str | None]:
    try:
        return data.decode(), None
    except UnicodeDecodeError:
        return data.decode(errors="backslashreplace"), data.hex()


def _label_wrapper(node: Node) -> tuple[Node | None, Node | None]:
    wrapper = next(
        (
            child
            for child in node.named_children
            if child.type in {"label", "name_colon", "value_argument_label"}
        ),
        None,
    )
    if wrapper is None:
        return None, None
    label = wrapper.named_children[0] if wrapper.named_children else wrapper
    operand = next(
        (
            child
            for child in node.named_children
            if child != wrapper and "comment" not in child.type
        ),
        None,
    )
    return label, operand


def _labelled_argument(node: Node) -> tuple[Node | None, Node | None]:
    label = node.child_by_field_name("name") or node.child_by_field_name("label")
    operand = node.child_by_field_name("value")
    separator = next(
        (index for index, child in enumerate(node.children) if child.type in {":", "="}), None
    )
    if separator is not None:
        label = label or next(
            (
                child
                for child in node.children[:separator]
                if child.is_named and "comment" not in child.type
            ),
            None,
        )
        operand = operand or next(
            (
                child
                for child in node.children[separator + 1 :]
                if child.is_named and "comment" not in child.type
            ),
            None,
        )
    if label is None:
        label, wrapped_operand = _label_wrapper(node)
        operand = operand or wrapped_operand
    return label, operand


def _julia_keyword(node: Node) -> tuple[Node, Node] | None:
    # Compound assignments have their own node type; destructuring is not a label.
    children = node.named_children
    if len(children) != 3:
        return None
    label, _, value = children
    return (label, value) if label.type == "identifier" else None


def _argument_label(node: Node) -> tuple[Node, Node] | None:
    if node.type == "assignment":
        return _julia_keyword(node)
    if node.type == "actual_binding":
        # Dafny admits both positional expressions and identifier := expression.
        match [child for child in node.children if "comment" not in child.type]:
            case [Node(type="identifier") as label, Node(type=":="), value]:
                return label, value
        return None
    if node.type in _LABELLED:
        label, value = _labelled_argument(node)
    elif node.type == "paren":
        label, value = node.child_by_field_name("arg_name"), node.child_by_field_name("arg_value")
    elif node.type == "pair":
        label, value = node.child_by_field_name("key"), node.child_by_field_name("value")
        if label is None or label.type != "hash_key_symbol":
            return None
    else:
        return None
    return (label, value) if label is not None and value is not None else None


def _argument(node: Node, index: int, path: str, data: bytes) -> CallArgument:
    kind: Literal["positional", "named", "unpacked", "implicit"] = "positional"
    name = None
    value = node
    if node.type == "command_parameter":
        # PowerShell syntax cannot distinguish a switch from a value-taking parameter.
        kind = "implicit"
    elif node.type in _UNPACKED or any(child.type in _UNPACKED for child in node.named_children):
        kind = "unpacked"
    else:
        labelled = _argument_label(node)
        if labelled is not None:
            label, operand = labelled
            kind, name, value = (
                "named",
                _source_text(data[label.start_byte : label.end_byte])[0],
                operand,
            )
    expression, raw = _source_text(data[value.start_byte : value.end_byte])
    return CallArgument(index, expression, make_location(value, path), kind, name, raw)


def _callee_receiver(callee: Node) -> Node | None:
    while callee.type == "expression":
        if len(callee.named_children) != 1:
            return None
        callee = callee.named_children[0]
    fields = {
        "member_access_expression": "expression",
        "selector_expression": "operand",
        "field_expression": "argument",
        "navigation_expression": "target",
        "method_index_expression": "table",
        "dot_index_expression": "table",
        "bracket_index_expression": "table",
    }
    receiver = (
        callee.child_by_field_name("object")
        or callee.child_by_field_name("value")
        or callee.child_by_field_name(fields.get(callee.type, "object"))
    )
    if receiver is None and callee.type == "navigation_expression":
        receiver = callee.named_children[0]
    return receiver


def _receiver(node: Node, path: str, data: bytes) -> CallArgument | None:
    receiver = (
        node.child_by_field_name("object")
        or node.child_by_field_name("receiver")
        or node.child_by_field_name("invocant")
    )
    if receiver is None:
        callee = node.child_by_field_name("function") or node.child_by_field_name("name")
        if callee is None and node.named_children:
            first = node.named_children[0]
            if first.type == "navigation_expression":
                callee = first
        if callee is not None:
            receiver = _callee_receiver(callee)
    return _argument(receiver, 0, path, data) if receiver is not None else None


def _receiver_span(first: Node, last: Node, path: str, data: bytes) -> CallArgument:
    text, raw = _source_text(data[first.start_byte : last.end_byte])
    return CallArgument(
        0,
        text,
        SourceLocation(
            path,
            first.start_point.row + 1,
            last.end_point.row + 1,
            first.start_point.column,
            last.end_point.column,
        ),
        expression_bytes=raw,
    )


def _dart_prefix(node: Node, path: str, data: bytes) -> tuple[int, CallArgument | None]:
    """Recover a Dart invocation prefix split across sibling selectors."""
    selectors = {"selector", "unconditional_assignable_selector"}
    prefix = []
    previous = node.prev_sibling
    while previous is not None:
        if "comment" in previous.type:
            pass
        elif previous.type in selectors:
            prefix.insert(0, previous)
        elif previous.is_named or previous.type in {"this", "super"}:
            prefix.insert(0, previous)
            break
        else:
            break
        previous = previous.prev_sibling
    if not prefix or prefix[0].type in selectors:
        return node.start_byte, None
    receiver = None
    if prefix[-1].type in selectors and not any(
        child.type == "argument_part" for child in prefix[-1].named_children
    ):
        receiver = _receiver_span(prefix[0], prefix[-2], path, data)
    return prefix[0].start_byte, receiver


type _Position = tuple[int, int | None, int, int | None]


def _position(location: SourceLocation) -> _Position:
    return location.start_line - 1, location.start_col, location.end_line - 1, location.end_col


def _application_edge(edge: CodeEdge, graph: CodeGraph) -> bool:
    return edge.kind == EdgeKind.CALLS or (
        edge.kind == EdgeKind.REFERENCES
        and (reference := graph._parse_state.reference(edge)) is not None
        and reference.application
    )


def _source_edges(graph: CodeGraph, path: str) -> list[CodeEdge]:
    return [
        edge
        for edge in graph.edges
        if _application_edge(edge, graph)
        and (
            edge.location is not None
            and edge.location.file_path == path
            or edge.location is None
            and edge.source_id in graph.nodes
            and graph.nodes[edge.source_id].location.file_path == path
        )
    ]


def _signature_declarations(graph: CodeGraph, path: str) -> dict[_Position, CodeUnit]:
    if not supports_binding(graph.language):
        return {}
    return {
        _position(unit.location): unit
        for unit in graph.nodes.values()
        if unit.location.file_path == path and unit.kind in {NodeKind.FUNCTION, NodeKind.METHOD}
    }


def _located_syntax(root: Node, wanted: set[_Position]) -> dict[_Position, Node] | None:
    """Resolve positive-width spans directly, preserving the full walk's tie break."""
    syntax = {}
    for position in wanted:
        row, column, end_row, end_column = position
        if column is None or end_column is None:
            continue
        start, end = (row, column), (end_row, end_column)
        if start >= end:
            # Multiple zero-width siblings may occupy one insertion point.
            return None
        node = root.named_descendant_for_point_range(start, end)
        best = None
        while node is not None and node.start_point == start and node.end_point == end:
            if best is None or node.named_child_count >= best.named_child_count:
                best = node
            if node == root:
                break
            node = node.parent
        if best is not None:
            syntax[position] = best
    return syntax


def _collect_syntax(
    root: Node,
    graph: CodeGraph,
    declarations: dict[_Position, CodeUnit],
    wanted: set[_Position],
    data: bytes,
) -> dict[_Position, Node]:
    if not declarations and (located := _located_syntax(root, wanted)) is not None:
        return located
    syntax: dict[_Position, Node] = {}
    pending = [root]
    while pending:
        node = pending.pop()
        start, end = node.start_point, node.end_point
        position = start.row, start.column, end.row, end.column
        if position in declarations:
            unit = declarations[position]
            profile = binding_profile(node, unit, data, graph.language)
            if profile is not None:
                graph.parameter_bindings[unit.id] = profile
        if position in wanted:
            syntax[position] = max(
                (syntax.get(position, node), node),
                key=lambda candidate: candidate.named_child_count,
            )
        pending.extend(node.named_children)
    return syntax


def _dart_selector(node: Node) -> Node:
    while node.parent is not None and node.parent.type in {"argument_part", "selector"}:
        node = node.parent
    return node


def _prefixed_invocation(root: Node, location: SourceLocation, language: str) -> Node | None:
    """Recover an invocation when its source span covers only part of a syntax node."""
    if language not in {"solidity", "swift", "dart"}:
        return None
    row, col, end_row, end_col = _position(location)
    if col is None or end_col is None:
        return None
    node = root.named_descendant_for_point_range((row, col), (end_row, end_col))
    if node is None or node.end_point != (end_row, end_col):
        return None
    if language == "dart":
        if node.type != "redirecting_factory_constructor_signature":
            return None
        assignment = first_child_by_type(node, "=")
        return node if assignment is not None and assignment.start_point == (row, col) else None
    if node.type != "call_expression":
        return None
    first = swift_start(node) if language == "swift" else callee_start(node)
    return node if first.start_point == (row, col) else None


def _invocation_prefix(
    invocation: Node, language: str, path: str, data: bytes
) -> tuple[int, CallArgument | None, list[str]]:
    if language == "swift" and invocation.type in {
        "call_expression",
        "consume_expression",
        "comparison_expression",
    }:
        start = swift_start(invocation)
        obj = swift_receiver(invocation)
        return start.start_byte, _receiver_span(start, obj, path, data) if obj else None, []
    if language == "solidity" and (obj := call_receiver(invocation)) is not None:
        first = callee_start(obj)
        return first.start_byte, _receiver_span(first, obj, path, data), []
    if language == "dart" and invocation.type == "selector":
        start, receiver = _dart_prefix(invocation, path, data)
        gaps = ["call_prefix_unavailable"] if start == invocation.start_byte else []
        return start, receiver, gaps
    if invocation.type == "redirecting_factory_constructor_signature":
        # The declared parameters do not supply explicit argument expressions.
        assignment = next(child for child in invocation.children if child.type == "=")
        return assignment.start_byte, None, []
    return invocation.start_byte, _receiver(invocation, path, data), []


class _Invocation(NamedTuple):
    text: str = ""
    raw: str | None = None
    arguments: tuple[CallArgument, ...] = ()
    receiver: CallArgument | None = None
    gaps: tuple[str, ...] = ()


def _c_result_operands(node: Node) -> list[Node]:
    """Only top-level commas separate arguments in a recovered (factory())(args)."""
    value = node.child_by_field_name("value")
    if value is None:  # The factory's type_descriptor spans the zero-argument call.
        return []
    item = next(c for c in value.named_children if not c.is_extra)
    operands = []
    while item.type == "comma_expression":
        left, item = (c for c in item.named_children if not c.is_extra)
        operands.append(left)
    return [*operands, item]


def _invocation_site(node: Node, language: str, path: str, data: bytes) -> _Invocation:
    node = _dart_selector(node) if language == "dart" else node
    if language == "dafny":
        # An allocation edge points to the type name. Its arguments belong to the RHS.
        typed = node.parent if node.type == "qualified_name" else node
        match typed:
            case Node(type="named_type", parent=Node(type="rhs") as rhs):
                node = rhs
    if language == "solidity" and node.type == "expression" and len(node.named_children) == 1:
        node = node.named_children[0]
    if language == "swift":
        _, operands, known = _operands(swift_arguments_owner(node))
        invocation = node
    elif language == "c" and node.type in {"type_descriptor", "cast_expression"}:
        invocation, operands, known = node, _c_result_operands(node), True
    else:
        invocation, operands, known = _operands(node)
    start, receiver, gaps = _invocation_prefix(invocation, language, path, data)
    text, raw = _source_text(data[start : invocation.end_byte])
    if raw is not None:
        gaps.append("source_encoding_unverified")
    arguments = []
    for index, operand in enumerate(operands):
        # Tree-sitter can insert a zero-width operand during error recovery.
        if operand.is_missing:
            known = False
            break
        arguments.append(_argument(operand, index, path, data))
    if language == "swift":
        for closure, label in trailing_closures(node):
            argument = _argument(closure, len(arguments), path, data)
            if label is not None:
                argument = replace(argument, kind="named", name=label)
            arguments.append(argument)
            known = True
    if not known:
        gaps.append("argument_syntax_unavailable")
    return _Invocation(text, raw, tuple(arguments), receiver, tuple(gaps))


def _call_site(
    edge: CodeEdge,
    graph: CodeGraph,
    syntax: dict[_Position, Node],
    data: bytes,
    *,
    root: Node,
    source_has_errors: bool,
    path: str,
    digest: str,
    source_key: tuple[str, str],
) -> CallSite:
    language = "c_sharp" if graph.language == "csharp" else graph.language
    deferred = bool(dict(edge.attributes).get("deferred"))
    location = edge.location or graph.nodes[edge.source_id].location
    execution = "deferred" if deferred else "call"
    node = syntax.get(_position(location))
    if node is None:
        node = _prefixed_invocation(root, location, language)
    if node is None:
        details = _Invocation(gaps=("call_syntax_unavailable",))
        execution = "deferred" if deferred else "unknown"
    else:
        details = _invocation_site(node, language, path, data)
    extra_gaps = [
        gap
        for present, gap in (
            (language in _IMPLICIT, "parameter_mapping_unverified"),
            (
                any(arg.kind == "unpacked" for arg in details.arguments),
                "unpacked_argument_mapping_unknown",
            ),
            (source_has_errors, "source_parse_errors"),
        )
        if present
    ]
    return CallSite(
        edge.source_id,
        language,
        location,
        digest,
        details.text,
        details.arguments,
        details.receiver,
        execution,
        details.gaps + tuple(extra_gaps),
        details.raw,
        source_key=source_key,
    )


def collect_call_sites(
    root: Node, path: str, graph: CodeGraph, *, source: bytes | None = None
) -> None:
    """Keep every located call, with explicit gaps where syntax or binding is unavailable."""
    data = (
        source
        if source is not None
        else (root.text if root.start_byte == 0 else Path(path).read_bytes())
    )
    if data is None:
        data = Path(path).read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    previous = graph.source_digests.get(path)
    if previous is not None and previous != digest:
        raise ValueError("Conflicting source bytes during call-site collection")
    graph.source_digests[path] = digest
    edges = _source_edges(graph, path)
    declarations = _signature_declarations(graph, path)
    if not edges and not declarations:
        return
    wanted = {_position(edge.location) for edge in edges if edge.location is not None}
    syntax = _collect_syntax(root, graph, declarations, wanted, data)
    source_key = source_path_key(path, graph.root_path)
    # A frontend can recover calls with a clean tree after recording diagnostics
    # on the original bytes. Keep that evidence on the sites from this file.
    source_has_errors = root.has_error or any(
        diagnostic.location.file_path == path
        and diagnostic.kind in {"syntax_error", "missing_syntax"}
        for diagnostic in graph.parse_diagnostics
    )
    for edge in edges:
        site = _call_site(
            edge,
            graph,
            syntax,
            data,
            root=root,
            source_has_errors=source_has_errors,
            path=path,
            digest=digest,
            source_key=source_key,
        )
        if edge.kind == EdgeKind.REFERENCES:
            graph._parse_state.call_sites[site.id] = site
        else:
            graph.add_call_site(site)


def finalize_call_sites(graph: CodeGraph) -> None:
    """Publish staged formal applications only after linking establishes their call role."""
    calls = {(edge.source_id, edge.location) for edge in graph.edges if edge.kind == EdgeKind.CALLS}
    for site in graph._parse_state.call_sites.values():
        if (site.caller_id, site.location) in calls:
            graph.add_call_site(replace(site, execution="call"))
    graph._parse_state.call_sites.clear()
