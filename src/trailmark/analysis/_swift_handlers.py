"""Bind SwiftUI startup, view callbacks and Vapor routes in inspected source."""

from collections.abc import Iterator
from pathlib import Path

from tree_sitter import Node

from trailmark._paths import lower_suffix
from trailmark.analysis._entrypoint_declarations import DeclarationCache
from trailmark.analysis._framework_attributes import api_tag
from trailmark.models.annotations import AssetValue, EntrypointKind, EntrypointTag, TrustLevel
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
            value = _callback_value(arg)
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


def _local_types(scope: Node) -> set[str]:
    """Local Swift type declarations take precedence over imported names."""
    return {
        _field(item, "name")
        for item in scope.named_children
        if item.type in {"class_declaration", "protocol_declaration", "typealias_declaration"}
        and not any(c.type == "extension" for c in item.children)
    }


def _vapor_types(names: set[str], hidden: set[str]) -> set[str]:
    available = names - hidden
    if "Vapor" not in hidden:
        available.update("Vapor." + name for name in names)
    return available


def _generic_bounds(scope: Node) -> dict[str, str]:
    """Include unconstrained names since they also shadow imported types."""
    generics = {}
    params = first_child_type(scope, {"type_parameters"})
    if params:
        for param in params.named_children:
            identifier = first_child_type(param, {"type_identifier"})
            if identifier:
                generics[node_text(identifier)] = _field(param, "name")
    return generics


def _callback_value(arg: Node) -> Node | None:
    """Unwrap grouping parentheses, keeping tuples and computed values opaque."""
    value = arg.child_by_field_name("value")
    while value is not None and value.type == "tuple_expression":
        if value.has_error or len([c for c in value.children if not c.is_extra]) != 3:
            return None
        value = value.child_by_field_name("value")
    return value


def _closure_arity_matches(value: Node, arity: int) -> bool:
    """Shorthand closure arguments leave the parameter list implicit."""
    signature = value.child_by_field_name("type")
    if signature is None:
        return True
    params = first_child_type(signature, {"lambda_function_type_parameters"})
    return (
        params is not None
        and sum(p.type == "lambda_parameter" for p in params.named_children) == arity
    )


def _takes_upgrade(method: Node, requests: set[str], sockets: set[str]) -> bool:
    """An onUpgrade method accepts (Request, WebSocket) and returns Void."""
    params = [p for p in method.named_children if p.type == "parameter"]
    if len(params) != 2 or any(
        c.type in {"type_parameters", "throws", "rethrows"} for c in method.children
    ):
        return False
    for param, expected in zip(params, (requests, sockets), strict=True):
        if any(c.type in {"parameter_modifiers", "..."} for c in param.children):
            return False
        typ = first_child_type(param, {"user_type"})
        if typ is None or node_text(typ) not in expected:
            return False
    # Swift also assigns the name field to an explicit return type.
    return all(
        node_text(t) in {"Void", "Swift.Void", "()"}
        for t in method.children_by_field_name("name")[1:]
    )


type _VaporMethods = dict[tuple[str, str], Node]


def _vapor_routes(
    fn: Node, methods: _VaporMethods, hidden: set[str], owner_bounds: dict[str, str]
) -> Iterator[tuple[Node, Node]]:
    """Track typed parameters and direct immutable groups in one function body."""
    body = fn.child_by_field_name("body")
    statements = first_child_type(body, {"statements"}) if body else None
    if not statements:
        return
    generics = owner_bounds | _generic_bounds(fn)
    hidden = hidden | generics.keys()
    builders = _vapor_types({"RouteBuilder", "RoutesBuilder"}, hidden)
    types = builders | _vapor_types({"Application", "Routes", "Router", "Droplet"}, hidden)
    types.update(name for name, bound in generics.items() if bound in builders)
    routers = {
        _field(p, "name")
        for p in fn.named_children
        if p.type == "parameter"
        and any(
            (t.type == "user_type" and node_text(t) in types)
            or (
                t.type in {"existential_type", "opaque_type"}
                and (base := first_child_type(t, {"user_type"}))
                and node_text(base) in builders
            )
            for t in p.named_children
        )
    }
    if not routers:
        return
    local_names = {_field(p, "name") for p in fn.named_children if p.type == "parameter"}
    yield from _route_statements(statements, routers, local_names, methods)


def _route_statements(
    statements: Node, routers: set[str], local_names: set[str], methods: _VaporMethods
) -> Iterator[tuple[Node, Node]]:
    """A do block can group routes and shadow names without changing the outer scope."""
    # A local function can be referenced before its declaration.
    functions = {
        _field(item, "name")
        for item in statements.named_children
        if item.type == "function_declaration"
    }
    local_names.update(functions)
    routers.difference_update(functions)
    for item in statements.named_children:
        if item.type == "do_statement":
            nested = first_child_type(item, {"statements"})
            if nested:
                yield from _route_statements(nested, routers.copy(), local_names.copy(), methods)
            continue
        if item.type == "property_declaration":
            name = _field(item, "name")
            local_names.add(name)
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
            routers.discard(name)
            continue
        if item.type != "call_expression":
            continue
        nav = first_child_type(item, {"navigation_expression"})
        suffix = first_child_type(item, {"call_suffix"})
        if not nav or not suffix or _field(nav, "target") not in routers:
            continue
        verb = _field(nav, "suffix")
        if verb not in {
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
        arguments = first_child_type(suffix, {"value_arguments"})
        if not arguments:
            continue
        args = [arg for arg in arguments.named_children if arg.type == "value_argument"]
        if not args:
            continue
        arg = args[-1]
        label = _field(arg, "name")
        if label == "use":
            # WebSocket upgrades receive two arguments. HTTP on() starts with an
            # unlabeled method, even when the route has no path components.
            if verb == ".webSocket" or (verb == ".on" and _field(args[0], "name")):
                continue
        elif label == "onUpgrade":
            if verb != ".webSocket":
                continue
        elif label != "handler":
            continue
        value = _callback_value(arg)
        if value is None:
            continue
        if value.type == "lambda_literal":
            arity = 2 if label == "onUpgrade" else 1
            if label != "handler" and _closure_arity_matches(value, arity):
                yield value, item
            continue
        name = node_text(value)
        role = "use" if label == "handler" else label
        if name not in local_names and (handler := methods.get((role, name.removeprefix("self.")))):
            yield handler, item


def _vapor_handlers(root: Node) -> Iterator[tuple[Node, Node]]:
    local = _local_types(root)
    for owner in root.named_children:
        if owner.type == "function_declaration":
            yield from _vapor_routes(owner, {}, local, {})
        if owner.type != "class_declaration" or not (body := owner.child_by_field_name("body")):
            continue
        bounds = _generic_bounds(owner)
        hidden = local | _local_types(body) | bounds.keys()
        requests = _vapor_types({"Request"}, hidden)
        sockets = _vapor_types({"WebSocket"}, hidden)
        methods: _VaporMethods = {}
        for name, method in _methods(body).items():
            if method is None:
                continue
            if _takes_one(method, requests):
                methods["use", name] = method
            elif _takes_upgrade(method, requests, sockets):
                methods["onUpgrade", name] = method
        for fn in body.named_children:
            if fn.type == "function_declaration":
                yield from _vapor_routes(fn, methods, hidden, bounds)


def _app_shadows(roots: dict[str, Node]) -> dict[Path, set[str]]:
    """Use the source directory as a bound on unqualified module lookup."""
    shadows: dict[Path, set[str]] = {}
    for path, root in roots.items():
        for item in root.named_children:
            if item.type not in {
                "class_declaration",
                "protocol_declaration",
                "typealias_declaration",
            }:
                continue
            name = _field(item, "name")
            if name not in {"App", "SwiftUI"} or any(c.type == "extension" for c in item.children):
                continue
            modifiers = first_child_type(item, {"modifiers"})
            local = modifiers and any(
                node_text(m) in {"private", "fileprivate"} for m in modifiers.named_children
            )
            shadows.setdefault(Path(path) if local else Path(path).parent, set()).add(name)
    return shadows


def _startup_types(root: Node, shadows: set[str]) -> Iterator[tuple[Node, Node, bool]]:
    """Find top-level @main types and check whether SwiftUI can supply main()."""
    imports = set()
    for item in root.named_children:
        if item.type != "import_declaration":
            continue
        identifier = first_child_type(item, {"identifier"})
        if identifier is None:
            continue
        path = node_text(identifier)
        if path == "SwiftUI.App" and not any(c.type == "protocol" for c in item.children):
            continue
        imports.add(path)
    names = set()
    if imports & {"SwiftUI", "SwiftUI.App"}:
        if "SwiftUI" not in shadows:
            names.add("SwiftUI.App")
        if "App" not in shadows and not any(
            i.endswith(".App") and i != "SwiftUI.App" for i in imports
        ):
            names.add("App")
    for item in root.named_children:
        if item.type != "class_declaration":
            continue
        modifiers = first_child_type(item, {"modifiers"})
        if modifiers:
            for marker in modifiers.named_children:
                if marker.type == "attribute" and node_text(marker) == "@main":
                    yield (
                        item,
                        marker,
                        any(
                            _field(base, "inherits_from") in names
                            for base in item.named_children
                            if base.type == "inheritance_specifier"
                        ),
                    )


def detect_swift_handlers(
    graph: CodeGraph,
    declarations: DeclarationCache,
    owners: dict[str, str],
    mains: dict[str, EntrypointTag],
) -> dict[str, EntrypointTag]:
    """Find source handlers and remove CLI fallbacks displaced by a known startup."""
    files: dict[str, dict[tuple[int, int | None], str]] = {}
    candidates: dict[Path, set[str]] = {}
    explicit: dict[str, set[str]] = {}
    startups: dict[Path, list[set[str] | None]] = {}
    for unit in graph.nodes.values():
        loc = unit.location
        if lower_suffix(loc.file_path) != ".swift":
            continue
        targets = files.setdefault(loc.file_path, {})
        if unit.kind in {
            NodeKind.FUNCTION,
            NodeKind.METHOD,
            NodeKind.STRUCT,
            NodeKind.CLASS,
            NodeKind.ENUM,
        }:
            targets[loc.start_line, loc.start_col] = unit.id
        if unit.id in mains:
            folder = Path(loc.file_path).parent
            candidates.setdefault(folder, set()).add(unit.id)
            owner = graph.nodes.get(owners.get(unit.id, ""))
            if (
                owner is not None
                and dict(unit.attributes).get("swift_static_labels") == ""
                and Path(owner.location.file_path).parent == folder
            ):
                explicit.setdefault(owner.id, set()).add(unit.id)
    roots = {path: root for path in files if (root := declarations.syntax_root(path)) is not None}
    shadows = _app_shadows(roots)
    result = {}
    for path, root in roots.items():
        targets = files[path]
        hidden = shadows.get(Path(path), set()) | shadows.get(Path(path).parent, set())
        for app, marker, swiftui in _startup_types(root, hidden):
            target = targets.get((app.start_point.row + 1, app.start_point.column))
            if target is None:
                continue
            # An empty set selects SwiftUI's default. None leaves the marker unresolved.
            choices = startups.setdefault(Path(path).parent, [])
            if target in explicit or not swiftui:
                choices.append(explicit.get(target))
                continue
            choices.append(set())
            result[target] = EntrypointTag(
                kind=EntrypointKind.USER_INPUT,
                trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
                description="SwiftUI App startup candidate",
                asset_value=AssetValue.HIGH,
            )
            graph.add_entrypoint_evidence(
                EntrypointEvidence(
                    target,
                    "heuristic",
                    "swiftui.app",
                    make_location(marker, path),
                    symbol="SwiftUI.App.main",
                    unresolved=("protocol_conformance", "runtime_activation"),
                )
            )
        imports = {node_text(c) for c in root.named_children if c.type == "import_declaration"}
        rules = []
        if "import SwiftUI" in imports:
            callbacks = (pair for owner in root.named_children for pair in _view_callbacks(owner))
            rules.append((callbacks, "swiftui.open_url", "SwiftUI URL callback"))
        if "import Vapor" in imports:
            rules.append((_vapor_handlers(root), "vapor.route", "Vapor route handler"))
        for handlers, rule, description in rules:
            for method, site in handlers:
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
    for folder, choices in startups.items():
        if len(choices) == 1 and choices[0] is not None:
            for node_id in candidates.get(folder, set()) - choices[0]:
                del mains[node_id]
    return result
