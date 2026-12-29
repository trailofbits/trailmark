"""Bind libuv stream callbacks and Qt user actions to inspected declarations."""

from pathlib import Path

from tree_sitter import Node

from trailmark._paths import lower_suffix
from trailmark.analysis._entrypoint_declarations import DeclarationCache
from trailmark.analysis._framework_attributes import api_tag
from trailmark.models.annotations import AssetValue, EntrypointKind, EntrypointTag
from trailmark.models.edges import EdgeKind
from trailmark.models.entrypoints import EntrypointEvidence
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, NodeKind
from trailmark.parsers._binding_index import ScopeIndex
from trailmark.parsers._callable_syntax import unwrap_callable
from trailmark.parsers._common import make_location, node_text

_CPP = {".cpp", ".cc", ".cxx"}
_UV = {
    "uv_listen": ("uv_stream_t", "int"),
    "uv_read_start": ("uv_stream_t", "ssize_t", "uv_buf_t"),
}
_QT_INPUTS = {
    "QAction::triggered",
    "QShortcut::activated",
    "QAbstractButton::clicked",
    "QPushButton::clicked",
    "QToolButton::clicked",
    "QLineEdit::returnPressed",
    "QLineEdit::textEdited",
    "QDialogButtonBox::accepted",
    "QDialogButtonBox::rejected",
}
_QT_TAG = EntrypointTag(
    EntrypointKind.USER_INPUT, description="Qt user action", asset_value=AssetValue.MEDIUM
)


def _address(node: Node) -> Node | None:
    if node.type == "pointer_expression" and node.child(0).type == "&":
        return node.child_by_field_name("argument")
    return None


def _qt_callback(args: list[Node]) -> Node | None:
    if len(args) not in {4, 5} or unwrap_callable(args[2]).type != "this":
        return None
    # (&Type::member) is a member pointer. &(Type::member) is not.
    signal = _address(unwrap_callable(args[1]))
    if not signal or node_text(signal) not in _QT_INPUTS:
        return None
    callback = unwrap_callable(args[3])
    if callback.type == "lambda_expression":
        return callback
    slot = _address(callback)
    return slot if slot and slot.type == "qualified_identifier" else None


def _ungroup(node: Node) -> Node:
    """Look through grouping while retaining the original registration span."""
    while node.type in {"parenthesized_expression", "parenthesized_declarator"}:
        parts = [c for c in node.named_children if not c.is_extra]
        if len(parts) != 1:
            break
        node = parts[0]
    return node


def _uv_parameter(param: Node, expected: str) -> bool:
    if param.type not in {"parameter_declaration", "optional_parameter_declaration"}:
        return False
    ty = param.child_by_field_name("type")
    if ty is None or node_text(ty) != expected:
        return False
    decl = param.child_by_field_name("declarator")
    if decl is not None:
        decl = _ungroup(decl)
    if expected in {"int", "ssize_t"}:
        return decl is None or decl.type == "identifier"
    # Stream pointers are mutable. Read buffers point to const data.
    qualifiers = {node_text(q) for q in param.named_children if q.type == "type_qualifier"}
    if qualifiers != ({"const"} if expected == "uv_buf_t" else set()):
        return False
    if decl is None or decl.type not in {
        "pointer_declarator",
        "abstract_pointer_declarator",
        "array_declarator",
        "abstract_array_declarator",
    }:
        return False
    inner = decl.child_by_field_name("declarator")
    return inner is None or inner.type == "identifier"


def _uv_signature(unit: CodeUnit, registrar: str, declarations: DeclarationCache) -> bool:
    """Read the complete parameter list, including unnamed slots and variadics."""
    if unit.kind != NodeKind.FUNCTION or not unit.return_type or unit.return_type.name != "void":
        return False
    node = declarations.declaration(unit)
    function = node.child_by_field_name("declarator") if node else None
    if not function or function.type != "function_declarator":
        return False
    params = function.child_by_field_name("parameters")
    if not params or params.has_error:
        return False
    # The C++ grammar exposes the ellipsis as an anonymous token.
    fields = [p for p in params.children if (p.is_named and not p.is_extra) or p.type == "..."]
    expected = _UV[registrar]
    return len(fields) == len(expected) and all(
        _uv_parameter(p, name) for p, name in zip(fields, expected, strict=True)
    )


def _qualified(node_id: str) -> str:
    # A definition linked to a class in a header retains its qualified ID
    # even when its display name is unqualified. Keep all overloads.
    return node_id.split(":", 1)[-1].partition("@")[0].replace(".", "::")


def detect_native_callbacks(
    graph: CodeGraph, declarations: DeclarationCache
) -> dict[str, EntrypointTag]:
    """Inspect only files with a candidate registrar call in the existing graph."""
    calls = []
    for edge in graph.edges:
        if edge.kind != EdgeKind.CALLS or not edge.location:
            continue
        name = edge.target_id.rsplit(":", 1)[-1]
        if name not in _UV and name != "connect":
            continue
        target = graph.nodes.get(edge.target_id)
        if target and target.kind != NodeKind.PROXY:
            continue
        ext = lower_suffix(edge.location.file_path)
        if ext not in _CPP and (ext != ".c" or name == "connect"):
            continue
        if not dict(edge.attributes).get("binding_blocked"):
            calls.append((edge.source_id, edge.location))
    if not calls:
        return {}

    slots: dict[tuple[Path, str], list[str]] = {}
    functions: dict[tuple[str, str], list[CodeUnit]] = {}
    paths = {location.file_path for _, location in calls}
    directories = {Path(path).parent for path in paths if lower_suffix(path) in _CPP}
    for unit in graph.nodes.values():
        if unit.kind not in {NodeKind.FUNCTION, NodeKind.METHOD}:
            continue
        path = unit.location.file_path
        ext = lower_suffix(path)
        if ext in _CPP and (parent := Path(path).parent) in directories:
            slots.setdefault((parent, _qualified(unit.id)), []).append(unit.id)
        if path in paths:
            functions.setdefault((path, unit.name), []).append(unit)

    result = {}
    scopes: dict[str, ScopeIndex] = {}
    for source, location in calls:
        path = location.file_path
        root = declarations.syntax_root(path)
        if root is None or location.start_col is None:
            continue
        point = location.start_line - 1, location.start_col
        call = root.named_descendant_for_point_range(point, point)
        while call and call.type != "call_expression" and call.start_point == point:
            call = call.parent
        if not call or call.type != "call_expression" or call.has_error:
            continue
        callee = call.child_by_field_name("function")
        arguments = call.child_by_field_name("arguments")
        if not callee or not arguments:
            continue
        args = [a for a in arguments.named_children if not a.is_extra]
        name = node_text(callee)
        if (registrar := node_text(unwrap_callable(callee))) in {"connect", "QObject::connect"}:
            name = registrar
            callback = _qt_callback(args)
            if not callback:
                continue
            if callback.type == "lambda_expression":
                symbol = f"$lambda@{callback.start_point.row + 1}_{callback.start_point.column}"
                targets = [u.id for u in functions.get((path, symbol), [])]
            else:
                symbol = node_text(callback)
                targets = slots.get((Path(path).parent, symbol), [])
                if _qualified(source).rpartition("::")[0] != symbol.rpartition("::")[0]:
                    targets = []
            tag = _QT_TAG
            rule = "qt.connect"
        elif len(args) == 3 and (name := node_text(_ungroup(callee))) in _UV:
            argument = _ungroup(args[2])
            callback = _ungroup(_address(argument) or argument)
            if callback.type != "identifier":
                continue
            symbol = node_text(callback)
            if path not in scopes:
                scopes[path] = ScopeIndex(
                    root,
                    frozenset({"function_definition", "compound_statement", "for_statement"}),
                    (("init_declarator", "declarator"), ("declaration", "declarator")),
                )
            scope = scopes[path]
            candidates = functions.get((path, symbol), [])
            owner = graph.nodes.get(source)
            if (
                not owner
                or any(p.name == symbol for p in owner.parameters)
                or scope.declaration(callback, symbol, True)
            ):
                candidates = []
            targets = [u.id for u in candidates if _uv_signature(u, name, declarations)]
            tag = api_tag("libuv stream callback")
            rule = "libuv.stream"
        else:
            continue
        resolved = len(targets) == 1
        for target in targets or [None]:
            graph.add_entrypoint_evidence(
                EntrypointEvidence(
                    target,
                    "heuristic",
                    rule,
                    make_location(call, path),
                    source_id=source,
                    symbol=symbol,
                    binding="resolved" if resolved else "ambiguous" if target else "unresolved",
                    details=(("registrar", name),),
                    unresolved=(() if resolved else ("handler_binding",)) + ("runtime_activation",),
                )
            )
        if resolved:
            result[targets[0]] = tag
    return result
