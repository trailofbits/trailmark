"""Bind SwiftUI view callbacks and Vapor routes in inspected source."""

from collections.abc import Iterator

from tree_sitter import Node

from trailmark._paths import lower_suffix
from trailmark.analysis._entrypoint_declarations import DeclarationCache
from trailmark.analysis._framework_attributes import api_tag
from trailmark.models.annotations import EntrypointTag
from trailmark.models.entrypoints import EntrypointEvidence
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind
from trailmark.parsers._common import make_location, node_text
from trailmark.parsers._simple import descendants, first_child_type


def _field(node: Node, name: str) -> str:
    child = node.child_by_field_name(name)
    return node_text(child) if child else ""


def _methods(body: Node) -> dict[str, Node | None]:
    """Overloaded names cannot be bound by a bare reference."""
    methods: dict[str, Node | None] = {}
    for member in body.named_children:
        if member.type == "function_declaration":
            name = _field(member, "name")
            methods[name] = member if name not in methods else None
    return methods


def _takes_one(method: Node, types: set[str]) -> bool:
    params = [p for p in method.named_children if p.type == "parameter"]
    return len(params) == 1 and any(
        node_text(t) in types for t in params[0].named_children if t.type == "user_type"
    )


def _view_owner(owner: Node) -> bool:
    return any(
        _field(c, "inherits_from").removeprefix("SwiftUI.")
        in {"View", "App", "Scene", "ViewModifier"}
        for c in owner.named_children
        if c.type == "inheritance_specifier"
    )


def _custom_url_receiver(nav: Node, owner: Node) -> bool:
    """Reject direct constructions of a local non-view with its own onOpenURL."""
    receiver = nav.child_by_field_name("target")
    if receiver is None or receiver.type != "call_expression":
        return False
    callee = first_child_type(receiver, {"simple_identifier"})
    root = owner.parent
    if callee is None or root is None:
        return False
    name = node_text(callee)
    return any(
        sibling.type == "class_declaration"
        and _field(sibling, "name") == name
        and not _view_owner(sibling)
        and (body := sibling.child_by_field_name("body")) is not None
        and "onOpenURL" in _methods(body)
        for sibling in root.named_children
    )


def _perform_value(arg: Node) -> Node | None:
    """Unwrap grouping parentheses, keeping tuples and computed values opaque."""
    value = arg.child_by_field_name("value")
    while value is not None and value.type == "tuple_expression":
        if value.has_error or len([c for c in value.children if not c.is_extra]) != 3:
            return None
        value = value.child_by_field_name("value")
    return value


def _view_callbacks(owner: Node) -> Iterator[tuple[Node, Node]]:
    """Resolve an unambiguous URL method bound by a SwiftUI view's body."""
    body = owner.child_by_field_name("body")
    if body is None or not _view_owner(owner):
        return
    methods = _methods(body)
    for member in body.named_children:
        if (
            member.type not in {"property_declaration", "function_declaration"}
            or _field(member, "name") != "body"
        ):
            continue
        shadowed = {
            _field(item, "name")
            for item in descendants(member)
            if item.type in {"property_declaration", "lambda_parameter", "function_declaration"}
        }
        for item in descendants(member):
            if item.type != "call_expression":
                continue
            nav = first_child_type(item, {"navigation_expression"})
            suffix = first_child_type(item, {"call_suffix"})
            if (
                not nav
                or not suffix
                or _field(nav, "suffix") != ".onOpenURL"
                or _custom_url_receiver(nav, owner)
            ):
                continue
            closure = first_child_type(suffix, {"lambda_literal"})
            if closure:
                yield closure, suffix
                continue
            args = first_child_type(suffix, {"value_arguments"})
            if not args or args.named_child_count != 1:
                continue
            arg = args.named_children[0]
            if _field(arg, "name") != "perform":
                continue
            value = _perform_value(arg)
            if value is None:
                continue
            if value.type == "lambda_literal":
                yield value, suffix
                continue
            target = node_text(value)
            if target in shadowed:
                continue
            method = methods.get(target.removeprefix("self."))
            if method is not None and _takes_one(method, {"URL", "Foundation.URL"}):
                yield method, suffix


def _vapor_routes(fn: Node, methods: dict[str, Node | None]) -> Iterator[tuple[Node, Node]]:
    """Track typed parameters and direct immutable groups in one function body."""
    body = fn.child_by_field_name("body")
    statements = first_child_type(body, {"statements"}) if body else None
    if not statements:
        return
    types = {"Application", "RoutesBuilder", "RouteBuilder", "Router", "Droplet"}
    params = first_child_type(fn, {"type_parameters"})
    if params:
        for param in params.named_children:
            if _field(param, "name").removeprefix("Vapor.") in {"RouteBuilder", "RoutesBuilder"}:
                identifier = first_child_type(param, {"type_identifier"})
                if identifier:
                    types.add(node_text(identifier))
    routers = {
        _field(p, "name")
        for p in fn.named_children
        if p.type == "parameter"
        and any(
            t.type == "user_type" and node_text(t).removeprefix("Vapor.") in types
            for t in p.named_children
        )
    }
    if not routers:
        return
    local_names = {_field(p, "name") for p in fn.named_children if p.type == "parameter"}
    yield from _route_statements(statements, routers, local_names, methods)


def _route_statements(
    statements: Node, routers: set[str], local_names: set[str], methods: dict[str, Node | None]
) -> Iterator[tuple[Node, Node]]:
    """A do block can group routes and shadow names without changing the outer scope."""
    for item in statements.named_children:
        if item.type == "do_statement":
            nested = first_child_type(item, {"statements"})
            if nested:
                yield from _route_statements(nested, routers.copy(), local_names.copy(), methods)
            continue
        if item.type in {"property_declaration", "function_declaration"}:
            name = _field(item, "name")
            local_names.add(name)
            routers.discard(name)
            binding = first_child_type(item, {"value_binding_pattern"})
            value = item.child_by_field_name("value")
            if (
                binding
                and node_text(binding) == "let"
                and value
                and value.type == "call_expression"
            ):
                nav = first_child_type(value, {"navigation_expression"})
                if nav and _field(nav, "target") in routers and _field(nav, "suffix") == ".grouped":
                    routers.add(name)
            continue
        if item.type != "call_expression":
            continue
        nav = first_child_type(item, {"navigation_expression"})
        suffix = first_child_type(item, {"call_suffix"})
        if not nav or not suffix or _field(nav, "target") not in routers:
            continue
        if _field(nav, "suffix") not in {
            ".get",
            ".post",
            ".put",
            ".delete",
            ".patch",
            ".on",
            ".webSocket",
        }:
            continue
        closure = first_child_type(suffix, {"lambda_literal"})
        if closure:
            yield closure, item
            continue
        args = first_child_type(suffix, {"value_arguments"})
        if args and args.named_child_count:
            arg = args.named_children[-1]
            name = _field(arg, "value")
            if _field(arg, "name") != "handler" or name in local_names:
                continue
            handler = methods.get(name.removeprefix("self."))
            if handler is not None and _takes_one(handler, {"Request", "Vapor.Request"}):
                yield handler, item


def _vapor_handlers(owner: Node) -> Iterator[tuple[Node, Node]]:
    if owner.type == "function_declaration":
        yield from _vapor_routes(owner, {})
    elif owner.type == "class_declaration" and (body := owner.child_by_field_name("body")):
        methods = _methods(body)
        for fn in body.named_children:
            if fn.type == "function_declaration":
                yield from _vapor_routes(fn, methods)


def detect_swift_handlers(
    graph: CodeGraph, declarations: DeclarationCache
) -> dict[str, EntrypointTag]:
    files: dict[str, dict[tuple[int, int | None], str]] = {}
    for unit in graph.nodes.values():
        loc = unit.location
        if (
            unit.kind in {NodeKind.FUNCTION, NodeKind.METHOD}
            and lower_suffix(loc.file_path) == ".swift"
        ):
            files.setdefault(loc.file_path, {})[loc.start_line, loc.start_col] = unit.id
    result = {}
    for path, targets in files.items():
        root = declarations.syntax_root(path)
        if root is None:
            continue
        imports = {node_text(c) for c in root.named_children if c.type == "import_declaration"}
        rules = []
        if "import SwiftUI" in imports:
            rules.append((_view_callbacks, "swiftui.open_url", "SwiftUI URL callback"))
        if "import Vapor" in imports:
            rules.append((_vapor_handlers, "vapor.route", "Vapor route handler"))
        for detector, rule, description in rules:
            for method, site in (pair for owner in root.named_children for pair in detector(owner)):
                target = targets.get((method.start_point.row + 1, method.start_point.column))
                if target is not None:
                    result[target] = api_tag(description)
                    graph.add_entrypoint_evidence(
                        EntrypointEvidence(
                            target,
                            "heuristic",
                            rule,
                            make_location(site, path),
                            unresolved=("runtime_activation",),
                        )
                    )
    return result
