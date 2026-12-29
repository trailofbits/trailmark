"""Bounded JavaScript and TypeScript module guard, route and Worker discovery.

Resolve package bindings, runtime globals and explicit API router exports.
Injected receivers without a proven binding can only supply candidate
evidence. Registration creates no call edge or proof of runtime activation.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from functools import cache, partial
from typing import TYPE_CHECKING

from tree_sitter import Node

from trailmark._paths import lower_suffix
from trailmark.models.annotations import AssetValue, EntrypointKind, EntrypointTag, TrustLevel
from trailmark.models.entrypoints import EntrypointEvidence
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, NodeKind
from trailmark.parsers._binding_index import ScopeIndex, pattern_names, syntax_nodes
from trailmark.parsers._callable_syntax import callable_parent, unwrap_callable
from trailmark.parsers._common import make_location, node_text
from trailmark.parsers._ecmascript import CALLABLES
from trailmark.parsers._ecmascript_imports import import_names, object_fields, string_literal

if TYPE_CHECKING:
    from trailmark.analysis._entrypoint_declarations import DeclarationCache

_EXTENSIONS = frozenset({".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"})
_METHODS = frozenset({"get", "post", "put", "patch", "delete", "head", "options", "all"})
_WORKER_EVENTS = frozenset({"fetch", "scheduled", "queue", "email", "tail", "trace"})
# Only known builder methods return the same instance.
_ELYSIA_FLUENT = _METHODS | {
    "route",
    "use",
    "group",
    "guard",
    "state",
    "decorate",
    "model",
    "derive",
    "resolve",
    "mapDerive",
    "mapResolve",
    "macro",
    "as",
    "headers",
    "on",
    "onRequest",
    "onParse",
    "onTransform",
    "onBeforeHandle",
    "onAfterHandle",
    "onMapResponse",
    "onAfterResponse",
    "onError",
    "onStart",
    "onStop",
    "trace",
}
_OPENAPI_HONO = "@hono/zod-openapi"
_HONO_FLUENT = _METHODS | {"use", "route", "basePath"}
_FLUENT = {
    "elysia": _ELYSIA_FLUENT,
    "express": _METHODS | {"use"},
    "fastify": _METHODS | {"route", "register", "addHook"},
    "koa": {"use"},
    "koa-router": _METHODS | {"use", "del", "prefix"},
    "hono": _HONO_FLUENT,
    _OPENAPI_HONO: _HONO_FLUENT | {"openapi"},
}
_DISPLAY_NAMES = {
    "elysia": "Elysia",
    "express": "Express",
    "fastify": "Fastify",
    "koa": "Koa",
    "hono": "Hono",
    "bun": "Bun",
    "deno": "Deno",
    "node": "Node.js",
    "router": "Custom router",
}
_SCOPES = CALLABLES | {
    "program",
    "statement_block",
    "switch_body",
    "class_body",
    "class",
    "class_declaration",
    "abstract_class_declaration",
    "class_static_block",
    "catch_clause",
    "for_statement",
    "for_in_statement",
}
_FIELDS = (
    ("variable_declarator", "name"),
    ("function_declaration", "name"),
    ("generator_function_declaration", "name"),
    ("class_declaration", "name"),
    ("assignment_expression", "left"),
    ("augmented_assignment_expression", "left"),
    ("catch_clause", "parameter"),
    ("for_in_statement", "left"),
)


@dataclass(frozen=True)
class _Value:
    kind: str
    node: Node | None = None
    package: str = ""
    exported: str = ""


_UNKNOWN = _Value("unknown")
_GLOBALS = {
    "require": _Value("require"),
    "module": _Value("module"),
    "Bun": _Value("runtime", package="bun"),
    "Deno": _Value("runtime", package="deno"),
}
_EXPORTS = {
    "elysia": {"Elysia": "constructor", "default": "constructor"},
    "express": {"default": "factory", "Router": "router"},
    "fastify": {"default": "factory", "fastify": "factory"},
    "koa": {"default": "constructor"},
    "koa-router": {"default": "constructor", "Router": "constructor"},
    "hono": {"Hono": "constructor"},
    _OPENAPI_HONO: {"OpenAPIHono": "constructor", "createRoute": "openapi_factory"},
    "http": {"default": "namespace", "createServer": "node_server"},
    "https": {"default": "namespace", "createServer": "node_server"},
}
_RECEIVER_TYPES = {
    ("fastify", "FastifyInstance"): "fastify",
    ("hono", "Hono"): "hono",
    (_OPENAPI_HONO, "OpenAPIHono"): _OPENAPI_HONO,
}
_TYPE_DECLARATIONS = frozenset(
    {
        "type_alias_declaration",
        "interface_declaration",
        "class_declaration",
        "abstract_class_declaration",
        "type_parameter",
    }
)


@dataclass(frozen=True)
class _Route:
    framework: str
    method: str
    path: Node | None
    handlers: list[Node]
    handler_file: str | None = None
    unresolved: tuple[str, ...] = ()


def record_ecmascript_entrypoints(
    graph: CodeGraph, declarations: DeclarationCache, result: dict[str, EntrypointTag]
) -> None:
    """Keep explicit HTTP handlers ahead of guarded CLI calls to the same function."""
    files: dict[str, dict[tuple[int, int | None], CodeUnit]] = {}
    modules = {}
    for unit in graph.nodes.values():
        path = unit.location.file_path
        if lower_suffix(path) in _EXTENSIONS:
            units = files.setdefault(path, {})
            if unit.kind == NodeKind.MODULE:
                modules[path] = unit.id
            elif unit.kind in {NodeKind.FUNCTION, NodeKind.METHOD}:
                units[(unit.location.start_line, unit.location.start_col)] = unit

    def selected_module(path: str, specifier: str) -> str | None:
        # Only consult selected files. A TypeScript import can spell the emitted
        # .js path when no exact file and just one matching source are selected.
        target = os.path.normpath(os.path.join(os.path.dirname(path), specifier))
        if target in files:
            return target
        if path.endswith((".ts", ".tsx")) and target.endswith(".js"):
            candidates = [
                target[:-3] + ext for ext in (".ts", ".tsx") if target[:-3] + ext in files
            ]
            if len(candidates) == 1:
                return candidates[0]
        return None

    @cache
    def direct_exports(target_path: str) -> dict[str, CodeUnit | None]:
        return _direct_exports(target_path, files[target_path].values(), declarations)

    @cache
    def route_exports(path: str) -> dict[str, _Value]:
        root = declarations.syntax_root(path)
        return _route_exports(root) if root is not None else {}

    def imported_route(path: str, value: _Value) -> _Route | None:
        # Only named exports with at most one named re-export.
        for _ in range(2):
            target = selected_module(path, value.package)
            if target is None:
                return None
            value = route_exports(target).get(value.exported, _UNKNOWN)
            if value.kind == "object" and value.node is not None:
                route = _fastify_route("route", [value.node])
                # Never resolve an identifier from another module in the calling scope.
                if route and route.handlers[0].type in CALLABLES:
                    return replace(route, handler_file=target)
            if value.kind != "imported":
                return None
            path = target
        return None

    def target(path: str, value: _Value) -> CodeUnit | None:
        if value.kind == "imported":
            module = selected_module(path, value.package)
            return direct_exports(module).get(value.exported) if module else None
        if value.kind == "handler" and value.node is not None:
            position = value.node.start_point
            return files[path].get((position.row + 1, position.column))
        return None

    for path in files:
        root = declarations.syntax_root(path)
        if root is None:
            continue
        imports, receiver_types = _imports(root)
        calls = list(_guard_calls(root)) if path in modules and lower_suffix(path) != ".cjs" else []
        routes = (
            bool(receiver_types)
            or any(
                value.kind != "imported" or value.exported == "RouteType"
                for value in imports.values()
            )
            or _may_use_runtime(root.text or b"")
        )
        if not routes and not calls:
            continue
        analyzer = _Analyzer(root, imports, receiver_types, partial(imported_route, path))
        if calls and not _may_change_launch_flag(root):
            for call, callee, value in analyzer.guarded_targets(calls):
                unit = target(path, value)
                if unit is None:
                    continue
                # Calling a generator creates an iterator without entering its body.
                declaration = declarations.declaration(unit)
                if not declaration or declaration.type not in {
                    "function_declaration",
                    "function_expression",
                    "arrow_function",
                }:
                    continue
                graph.add_entrypoint_evidence(
                    EntrypointEvidence(
                        unit.id,
                        "heuristic",
                        "ecmascript.main_guard",
                        make_location(call, path),
                        source_id=modules[path],
                        symbol=node_text(callee)[:120],
                        unresolved=("runtime_activation", "module_loader", "launcher_version"),
                    )
                )
                if unit.name != "main":
                    result.setdefault(
                        unit.id,
                        EntrypointTag(
                            EntrypointKind.USER_INPUT,
                            TrustLevel.TRUSTED_INTERNAL,
                            "ECMAScript module guard",
                            AssetValue.LOW,
                        ),
                    )
        if not routes:
            continue
        for site, route in analyzer.registrations(root):
            for handler in route.handlers:
                value = _UNKNOWN if route.unresolved else analyzer.value(handler)
                if value.kind not in {"imported", "handler", "unknown"}:
                    continue  # Static responses and mounted routers have no callable node.
                unit = target(route.handler_file or path, value)
                graph.add_entrypoint_evidence(_evidence(path, site, route, handler, unit))
                if unit is not None:
                    result[unit.id] = EntrypointTag(
                        kind=EntrypointKind.API,
                        trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
                        asset_value=AssetValue.HIGH,
                        description=(
                            "Cloudflare Worker handler (convention)"
                            if route.framework == "cloudflare"
                            else f"{_DISPLAY_NAMES[route.framework]} HTTP route handler"
                        ),
                    )


def _guard_calls(root: Node) -> Iterator[Node]:
    """Accept direct expression statements in a top-level if (import.meta.main)."""
    for statement in root.named_children:
        if statement.type != "if_statement" or statement.has_error:
            continue
        condition = statement.child_by_field_name("condition")
        body = statement.child_by_field_name("consequence")
        if not condition or not body:
            continue
        test = unwrap_callable(condition)
        owner = test.child_by_field_name("object")
        prop = test.child_by_field_name("property")
        if (
            test.type != "member_expression"
            or test.child_by_field_name("optional_chain")
            or not owner
            or owner.type != "meta_property"
            or owner.child(0).type != "import"
            or not prop
            or prop.text != b"main"
        ):
            continue
        for item in body.named_children if body.type == "statement_block" else [body]:
            if item.type != "expression_statement":
                continue
            expression = next((n for n in item.named_children if not n.is_extra), None)
            if expression is None:
                continue
            call = unwrap_callable(expression)
            if call.type == "await_expression":
                argument = next((n for n in call.named_children if not n.is_extra), None)
                if argument is None:
                    continue
                call = unwrap_callable(argument)
            if call.type == "call_expression" and not any(
                child.type in {"?.", "optional_chain"} for child in call.children
            ):
                yield call


def _may_change_launch_flag(root: Node) -> bool:
    """Decline writes and escapes of the host's mutable import.meta object."""
    for meta in syntax_nodes(root, frozenset({"meta_property"})):
        if meta.child(0).type != "import":
            continue
        member = callable_parent(meta)
        if not member or member.type != "member_expression":
            return True
        prop = member.child_by_field_name("property")
        if not prop or prop.text != b"main":
            continue
        parent = callable_parent(member)
        if not parent:
            continue
        if parent.type in {"update_expression", "pair_pattern", "array_pattern"}:
            return True
        if parent.type == "unary_expression" and parent.child(0).type == "delete":
            return True
        if parent.type in {
            "assignment_expression",
            "augmented_assignment_expression",
            "for_in_statement",
        }:
            left = parent.child_by_field_name("left")
            if left and unwrap_callable(left) == member:
                return True
    return False


def _direct_exports(
    path: str, units: Iterable[CodeUnit], declarations: DeclarationCache
) -> dict[str, CodeUnit | None]:
    """Recognize direct, unreassigned ESM callable exports at a selected path."""
    root = declarations.syntax_root(path)
    if root is None:
        return {}
    sites = set()
    for statement in root.named_children:
        if statement.type != "export_statement":
            continue
        decl = statement.child_by_field_name("declaration") or statement.child_by_field_name(
            "value"
        )
        if decl is not None and (
            decl.type in CALLABLES or any(child.type == "const" for child in decl.children)
        ):
            sites.add((statement.start_point.row + 1, statement.start_point.column))
    if not sites:
        return {}
    written = _Analyzer(root, {}, {}).written
    result: dict[str, CodeUnit | None] = {}
    for unit in units:
        for fact in declarations.module_exports(unit):
            if (fact.location.start_line, fact.location.start_col) in sites:
                if fact.indirect or unit.name in written or fact.name in result:
                    result[fact.name] = None
                else:
                    result[fact.name] = unit
    return result


def wrapped_route_exports(root: Node, names: frozenset[str]) -> dict[Node, dict[str, Node | None]]:
    """Index route.* call results by export statement, bypassing generic argument lookup."""
    analyzer = None
    result: dict[Node, dict[str, Node | None]] = {}
    for statement in root.named_children:
        if statement.type != "export_statement":
            continue
        declaration = statement.child_by_field_name("declaration")
        if not declaration or not any(c.type == "const" for c in declaration.children):
            continue
        for item in declaration.named_children:
            name = item.child_by_field_name("name")
            value = item.child_by_field_name("value")
            if not name or node_text(name) not in names or not value:
                continue
            call = unwrap_callable(value)
            if call.type == "call_expression":
                analyzer = analyzer or _Analyzer(root, {}, {})
                result.setdefault(statement, {})[node_text(name)] = analyzer.wrapped_export(call)
    return result


def _route_exports(root: Node) -> dict[str, _Value]:
    """Index direct object exports and explicit relative re-exports for Fastify."""
    exports: dict[str, _Value] = {}
    analyzer = _Analyzer(root, {}, {})
    for statement in root.named_children:
        if statement.type != "export_statement" or any(
            c.type == "type" for c in statement.children
        ):
            continue
        decl = statement.child_by_field_name("declaration")
        if decl and any(c.type == "const" for c in decl.children):
            for item in decl.named_children:
                name = item.child_by_field_name("name")
                value = item.child_by_field_name("value")
                if not name or name.type != "identifier" or not value:
                    continue
                key = node_text(name)
                obj = unwrap_callable(value)
                if key in exports or key in analyzer.written or key in analyzer.modified_objects:
                    exports[key] = _UNKNOWN
                elif obj.type == "object":
                    exports[key] = _Value("object", obj)
        source = statement.child_by_field_name("source")
        clause = next((c for c in statement.named_children if c.type == "export_clause"), None)
        package = string_literal(source) if source else None
        if not clause or not package or not package.startswith(("./", "../")):
            continue
        for spec in clause.named_children:
            local = spec.child_by_field_name("name")
            if not local or any(c.type == "type" for c in spec.children):
                continue
            key = node_text(spec.child_by_field_name("alias") or local)
            exports[key] = _UNKNOWN if key in exports else _export(package, node_text(local))
    return exports


def _may_use_runtime(source: bytes) -> bool:
    """Skip building a scope index on unrelated modules, including most CommonJS."""
    return (
        b"Deno" in source
        or b"Bun" in source
        or b"default" in source
        and any(event.encode() in source for event in _WORKER_EVENTS)
        or b"require" in source
        and (
            b"module.exports" in source
            and (b"app" in source or b"router" in source)
            or any(package.encode() in source for package in _EXPORTS)
        )
    )


def _evidence(
    path: str, call: Node, route: _Route, handler: Node, unit: CodeUnit | None
) -> EntrypointEvidence:
    route_path = string_literal(route.path) if route.path is not None else None
    return EntrypointEvidence(
        unit.id if unit else None,
        "heuristic",
        f"{route.framework}.route",
        make_location(call, path),
        symbol=node_text(handler)[:120],
        binding="resolved" if unit else "unresolved",
        details=(("framework", route.framework), ("method", route.method), ("path", route_path)),
        arguments=(node_text(route.path)[:120],) if route.path is not None else (),
        unresolved=(("handler_binding",) if unit is None else ())
        + (("route_path",) if route.path is not None and route_path is None else ())
        + (("route_method",) if route.method == "dynamic" else ())
        + route.unresolved
        + ("registrar_semantics", "runtime_activation"),
    )


class _Analyzer:
    def __init__(
        self,
        root: Node,
        imports: dict[str, _Value],
        receiver_types: dict[str, str],
        imported_route: Callable[[_Value], _Route | None] | None = None,
    ) -> None:
        self.imports = imports
        self.receiver_types = receiver_types
        self.imported_route = imported_route
        self.index = ScopeIndex(root, _SCOPES, _FIELDS)
        self.cache: dict[int, _Value] = {}
        # A write in any branch makes the name unsafe to resolve through its initializer.
        self.written: set[str] = set()
        self.modified_objects: set[str] = set()
        self.replaced_openapi: set[str] = set()
        modified_routers: set[str] = set()
        for node in syntax_nodes(
            root,
            _TYPE_DECLARATIONS
            | frozenset(
                {
                    "assignment_expression",
                    "augmented_assignment_expression",
                    "update_expression",
                    "for_in_statement",
                }
            ),
        ):
            if node.type in _TYPE_DECLARATIONS:
                # Avoid attributing locally defined types to a framework import.
                if name := node.child_by_field_name("name"):
                    self.receiver_types.pop(node_text(name), None)
                continue
            if node.type == "for_in_statement" and any(
                child.type in {"const", "let", "var"} for child in node.children
            ):
                continue
            target = node.child_by_field_name("left") or node.child_by_field_name("argument")
            if target is not None:
                self.written.update(pattern_names(target))
                if target.type in {"member_expression", "subscript_expression"}:
                    obj = target.child_by_field_name("object")
                    if obj is not None:
                        aliases = self._aliases(obj)
                        self.modified_objects.update(aliases)
                        prop = target.child_by_field_name("property")
                        if prop is None or node_text(prop) == "openapi":
                            self.replaced_openapi.update(aliases)
                        if prop is None or node_text(prop) in _METHODS:
                            modified_routers.update(aliases)
        self.custom_router = None
        if any(v.exported == "RouteType" for v in imports.values()):
            self.custom_router = self._exported_router(root, modified_routers)

    def _aliases(self, obj: Node) -> set[str]:
        """A write through a local object alias can also change its initializer."""
        names = set()
        obj = unwrap_callable(obj)
        while obj.type == "identifier" and (name := node_text(obj)) not in names:
            names.add(name)
            declaration = self.index.declaration(obj, name, ordered=False)
            if not declaration or declaration.type != "variable_declarator":
                break
            binding = declaration.child_by_field_name("name")
            value = declaration.child_by_field_name("value")
            if not binding or binding.type != "identifier" or not value:
                break
            obj = unwrap_callable(value)
        return names

    def guarded_targets(self, calls: list[Node]) -> Iterator[tuple[Node, Node, _Value]]:
        """Bind immediate calls without following arbitrary expressions or aliases."""
        ambiguous = {
            binding.id
            for scope in self.index.scopes.values()
            for bindings in scope.declarations.values()
            if len(bindings) > 1
            for binding in bindings
        }
        for call in calls:
            function = call.child_by_field_name("function")
            if not function:
                continue
            callee = unwrap_callable(function)
            name = node_text(callee)
            if callee.type != "identifier" or name in self.written:
                continue
            declaration = self.index.declaration(callee, name, ordered=False)
            if declaration is None:
                if (value := self.imports.get(name)) and value.kind == "imported":
                    yield call, callee, value
            elif declaration.id not in ambiguous and (callback := self._direct_callback(callee)):
                yield call, callee, _Value("handler", callback)

    def _direct_callback(self, reference: Node) -> Node | None:
        """Resolve one unmodified function declaration or an earlier callable const."""
        name = node_text(reference)
        declaration = self.index.declaration(reference, name, ordered=False)
        if not declaration or name in self.written:
            return None
        if declaration.type == "function_declaration":
            return declaration
        if declaration.type != "variable_declarator" or declaration.end_byte > reference.start_byte:
            return None
        parent = declaration.parent
        binding = declaration.child_by_field_name("name")
        value = declaration.child_by_field_name("value")
        if (
            not parent
            or not any(c.type == "const" for c in parent.children)
            or not binding
            or binding.type != "identifier"
            or not value
        ):
            return None
        function = unwrap_callable(value)
        return function if function.type in {"arrow_function", "function_expression"} else None

    def wrapped_export(self, call: Node) -> Node | None:
        """A visible factory's return takes precedence over its callback arguments."""
        callee = call.child_by_field_name("function")
        if not callee or call.has_error:
            return None
        callee = unwrap_callable(callee)
        if callee.type == "identifier" and self.index.declaration(
            callee, node_text(callee), ordered=False
        ):
            factory = self._direct_callback(callee)
            return _returned_callback(factory).node if factory else None
        if callee.type in CALLABLES:
            return _returned_callback(callee).node
        args = _arguments(call)
        if len(args) != 1:
            return None
        operand = unwrap_callable(args[0])
        if operand.type == "identifier":
            return self._direct_callback(operand)
        if operand.type == "object":
            handler = object_fields(operand).get("handler")
            return handler if handler and handler.type in CALLABLES else None
        return operand if operand.type in CALLABLES else None

    def _exported_router(self, root: Node, modified: set[str]) -> Node | None:
        """Require a default-exported router and explicit imported API route kind."""
        for statement in root.named_children:
            if statement.type != "export_statement" or not any(
                c.type == "default" for c in statement.children
            ):
                continue
            ref = statement.child_by_field_name("value")
            if not ref or ref.type != "identifier" or node_text(ref) in modified:
                continue
            decl = self.index.declaration(ref, node_text(ref), ordered=False)
            if not decl or decl.type != "variable_declarator" or decl.end_byte > ref.start_byte:
                continue
            if not decl.parent or not any(c.type == "const" for c in decl.parent.children):
                continue
            value = decl.child_by_field_name("value")
            if not value or value.type != "new_expression":
                continue
            ctor = value.child_by_field_name("constructor")
            args = _arguments(value)
            if not ctor or ctor.type != "identifier" or len(args) != 1:
                continue
            router = self.value(ctor)
            name = node_text(ctor) if router.exported == "default" else router.exported
            enum = args[0].child_by_field_name("object")
            kind = args[0].child_by_field_name("property")
            if (
                router.kind == "imported"
                and name == "Router"
                and enum
                and self.value(enum).exported == "RouteType"
                and kind
                and kind.text in {b"Api", b"API"}
            ):
                return value
        return None

    def value(self, node: Node, depth: int = 0) -> _Value:
        if depth >= 64:
            return _UNKNOWN
        node = unwrap_callable(node)
        if node.id not in self.cache:
            self.cache[node.id] = _UNKNOWN  # Cyclic aliases stay unresolved.
            self.cache[node.id] = self._value(node, depth + 1)
        return self.cache[node.id]

    def _value(self, node: Node, depth: int) -> _Value:
        if node.type in CALLABLES:
            return _Value("handler", node)
        if node.type == "object":
            return _Value("object", node)
        if node.type in {
            "string",
            "template_string",
            "number",
            "true",
            "false",
            "null",
            "array",
        }:
            return _Value("static")
        if node.type in {"identifier", "shorthand_property_identifier"}:
            name = node_text(node)
            if name in self.written:
                return _UNKNOWN
            declaration = self.index.declaration(node, name, ordered=False)
            if declaration is None:
                return self.imports.get(name, _GLOBALS.get(name, _UNKNOWN))
            if declaration.type in {"function_declaration", "generator_function_declaration"}:
                return _Value("handler", declaration)
            if declaration.type in {"required_parameter", "optional_parameter", "identifier"}:
                if declaration.child_by_field_name("type") is not None:
                    return self._typed_parameter(declaration)
                return self._plugin_parameter(declaration, depth)
            if declaration.type == "variable_declarator":
                binding = declaration.child_by_field_name("name")
                parent = declaration.parent
                if binding is None or parent is None:
                    return _UNKNOWN
                value = declaration.child_by_field_name("value")
                if value is not None:
                    if not any(child.type == "const" for child in parent.children):
                        # Older CommonJS modules use mutable declarations for
                        # package bindings. Writes disqualify the name above.
                        if binding.type == "identifier" and declaration.end_byte <= node.start_byte:
                            resolved = self.value(value, depth)
                            if resolved.package in {"http", "https"} or (
                                resolved.package == "express"
                                and any(child.type == "let" for child in parent.children)
                            ):
                                return resolved
                        return _UNKNOWN
                    if binding.type == "identifier":
                        resolved = self.value(value, depth)
                        if (
                            resolved.kind in {"object", "openapi_schema"}
                            and name in self.modified_objects
                        ):
                            return _UNKNOWN
                        if (
                            resolved.kind in {"object", "openapi_schema", "custom_router"}
                            and declaration.end_byte > node.start_byte
                        ):
                            return _UNKNOWN
                        return resolved
                    if binding.type == "object_pattern":
                        return _destructured(binding, name, self.value(value, depth))
            return _UNKNOWN
        if node.type == "member_expression":
            receiver = node.child_by_field_name("object")
            member = node.child_by_field_name("property")
            if receiver is not None and member is not None:
                return _package_member(self.value(receiver, depth), node_text(member))
        if node.type == "new_expression":
            if node == self.custom_router:
                return _Value("custom_router")
            constructor = node.child_by_field_name("constructor")
            if constructor is not None:
                factory = self.value(constructor, depth)
                if factory.kind in {"constructor", "router"}:
                    return _Value("instance", package=factory.package)
        if node.type == "call_expression":
            return self._call(node, depth)
        return _UNKNOWN

    def _typed_parameter(self, parameter: Node) -> _Value:
        binding = parameter.child_by_field_name("pattern")
        annotation = parameter.child_by_field_name("type")
        if binding is None or binding.type != "identifier" or annotation is None:
            return _UNKNOWN
        typ = annotation
        while typ.type in {"type_annotation", "parenthesized_type"}:
            types = [child for child in typ.named_children if not child.is_extra]
            if typ.has_error or len(types) != 1:
                return _UNKNOWN
            typ = types[0]
        if typ.type == "generic_type":
            typ = typ.child_by_field_name("name")
        if (
            typ is not None
            and typ.type == "type_identifier"
            and (package := self.receiver_types.get(node_text(typ)))
        ):
            return _Value("instance", package=package)
        return _UNKNOWN

    def _plugin_parameter(self, param: Node, depth: int) -> _Value:
        """Bind the first parameter of a recognized inline router callback."""
        fn = param.parent
        if fn is not None and fn.type == "formal_parameters":
            if next((n for n in fn.named_children if not n.is_extra), None) != param:
                return _UNKNOWN
            fn = fn.parent
        elif not fn or fn.child_by_field_name("parameter") != param:
            return _UNKNOWN
        if fn is None or fn.type not in {"arrow_function", "function_expression"}:
            return _UNKNOWN
        if param.type == "required_parameter":
            pattern = param.child_by_field_name("pattern")
            if not pattern or pattern.type != "identifier" or param.child_by_field_name("value"):
                return _UNKNOWN
        args = fn.parent
        call = args.parent if args and args.type == "arguments" else None
        if not call or not (member := _member(call)):
            return _UNKNOWN
        receiver, method = member
        if method not in {"register", "group", "guard"}:
            return _UNKNOWN
        arguments = _arguments(call)
        owner = self.value(receiver, depth)
        if owner.kind != "instance":
            return _UNKNOWN
        if method == "register":
            return owner if owner.package == "fastify" and arguments[:1] == [fn] else _UNKNOWN
        if (
            owner.package != "elysia"
            or arguments[-1:] != [fn]
            or param.type == "optional_parameter"
            or any(arg.type == "spread_element" for arg in arguments)
            or any(child.type == "async" for child in fn.children)
        ):
            return _UNKNOWN
        # Elysia chooses group(prefix, options, run) only when options is
        # an object. A function in that slot is itself the group callback.
        if method == "group":
            arguments = arguments[1:]
            if len(arguments) == 1:
                return owner
        if len(arguments) == 2 and self.value(arguments[0], depth).kind == "object":
            return owner
        return _UNKNOWN

    def _call(self, call: Node, depth: int) -> _Value:
        member = _member(call)
        if member is not None:
            receiver, method = member
            owner = self.value(receiver, depth)
            if owner.kind == "express_route" and method in _METHODS:
                return owner
            if owner.kind == "instance":
                if method == "openapi" and self.replaced_openapi & self._aliases(receiver):
                    return _UNKNOWN
                if owner.package == "express":
                    args = _arguments(call)
                    if method == "route" and len(args) == 1 and args[0].type != "spread_element":
                        return _Value("express_route", args[0])
                    if method == "get" and len(args) < 2:
                        return _UNKNOWN  # app.get(setting) returns the setting.
                return owner if method in _FLUENT[owner.package] else _UNKNOWN
        callee = call.child_by_field_name("function")
        if callee is None:
            return _UNKNOWN
        factory = self.value(callee, depth)
        if factory.kind in {"factory", "router"}:
            return _Value("instance", package=factory.package)
        if factory.kind == "handler" and factory.node is not None:
            return _returned_callback(factory.node)
        if factory.kind == "openapi_factory":
            args = _arguments(call)
            if len(args) == 1 and (config := self.value(args[0], depth)).kind == "object":
                return _Value("openapi_schema", config.node)
        if factory.kind == "require":
            args = _arguments(call)
            package = string_literal(args[0]) if len(args) == 1 else None
            if package and package != "elysia":
                name = "$namespace" if package in {"hono", _OPENAPI_HONO} else "default"
                return _export(package, name)
        return _UNKNOWN

    def registrations(self, root: Node) -> Iterator[tuple[Node, _Route]]:
        for call in syntax_nodes(root, frozenset({"call_expression"})):
            if route := self.route(call):
                yield call, route
        for statement in root.named_children:
            if statement.type != "export_statement" or not any(
                child.type == "default" for child in statement.children
            ):
                continue
            expression = statement.child_by_field_name("value")
            if expression is None:
                continue
            obj = self.value(expression)
            if obj.kind != "object" or obj.node is None:
                continue
            fields = object_fields(obj.node)
            if _typed_worker(obj.node) or any(
                _worker_parameters(event, self.value(handler))
                for event, handler in fields.items()
                if event in _WORKER_EVENTS
            ):
                for event, handler in fields.items():
                    if event in _WORKER_EVENTS:
                        yield statement, _Route("cloudflare", event, None, [handler])

    def route(self, call: Node) -> _Route | None:
        member = _member(call)
        if member is None or member[1] == "createServer":
            callee = _registration_callee(call)
            if callee is None or callee.type not in {"identifier", "member_expression"}:
                return None
            kind = self.value(callee).kind
            if kind not in {"deno_serve", "node_server"}:
                return None
            args = _arguments(call)
            if len(args) not in {1, 2} or any(arg.type == "spread_element" for arg in args):
                return None
            if kind == "node_server":
                return _Route("node", "ALL", None, [args[-1]])
            # The Deno standard library's serve(handler, options) puts the
            # handler first, unlike the Deno.serve(options, handler) global.
            return _Route("deno", "ALL", None, [args[0]])
        receiver, method = member
        if method not in _METHODS | {"route", "use", "del", "serve", "openapi"}:
            return None
        owner = self.value(receiver)
        args = _arguments(call)
        if not args:
            return None
        if owner.kind == "instance" and owner.package == "elysia":
            return _elysia_route(method, args)
        if any(arg.type == "spread_element" for arg in args):
            return None
        if owner.kind == "runtime" and method == "serve":
            return _serve(owner.package, args)
        if method in _METHODS and len(args) == 2:
            if (
                owner.kind == "custom_router"
                and string_literal(args[0])
                and args[1].type in CALLABLES
            ):
                return _Route("router", method.upper(), args[0], [args[1]])
            if owner == _UNKNOWN and self._injected_wrapper(receiver, args[0], args[1]):
                return _Route(
                    "router",
                    method.upper(),
                    args[0],
                    [args[1]],
                    unresolved=("receiver_binding", "wrapper_result"),
                )
        if owner.kind == "express_route" and method in _METHODS:
            return _Route("express", method.upper(), owner.node, args)
        if owner.kind != "instance":
            return None
        package = owner.package
        if package == _OPENAPI_HONO:
            if method == "openapi":
                if self.replaced_openapi & self._aliases(receiver):
                    return None
                return self._openapi_route(args)
            package = "hono"
        if package == "fastify":
            if method == "route" and len(args) == 1:
                if self.modified_objects and self._aliases(args[0]) & self.modified_objects:
                    return None
                options = self.value(args[0])
                if options.kind == "imported" and self.imported_route is not None:
                    return self.imported_route(options)
                if options.kind == "object" and options.node is not None:
                    args = [options.node]
            return _fastify_route(method, args)
        framework = "koa" if package == "koa-router" else package
        if method == "use":
            if package == "koa":
                return _Route("koa", "ALL", None, args) if len(args) == 1 else None
            if string_literal(args[0]) is not None:
                return _Route(framework, "ALL", args[0], args[1:])
            return _Route(framework, "ALL", None, args)
        if package == "koa" or len(args) < 2:
            return None
        if package == "koa-router":
            if method == "del":
                method = "delete"
            if len(args) >= 3 and string_literal(args[1]) is not None:
                args = args[1:]  # router.get(name, path, ...handlers)
        if method not in _METHODS:
            return None
        return _Route(framework, method.upper(), args[0], args[1:])

    def _openapi_route(self, args: list[Node]) -> _Route | None:
        """OpenAPIHono.openapi(config, handler, hook?) registers only the second argument."""
        if len(args) not in {2, 3}:
            return None
        config = self.value(args[0])
        if config.kind not in {"object", "openapi_schema"} or config.node is None:
            return None
        fields = object_fields(config.node)
        if not {"method", "path"} <= fields.keys():
            return None
        method = string_literal(fields["method"])
        # Keep the written OpenAPI template, before Hono rewrites path parameters.
        return _Route("hono", method.upper() if method else "dynamic", fields["path"], [args[1]])

    def _injected_wrapper(self, receiver: Node, path: Node, handler: Node) -> bool:
        """Keep a CommonJS route setup candidate without guessing injected values."""
        if (
            receiver.type != "identifier"
            or receiver.text not in {b"app", b"router"}
            or node_text(receiver) in self.written
            or not (string_literal(path) or "").startswith("/")
            or handler.type != "call_expression"
            or not (wrapper := _member(handler))
            or self.value(wrapper[0]).kind != "imported"
        ):
            return False
        args = _arguments(handler)
        if len(args) != 1 or args[0].type != "member_expression":
            return False
        base = args[0]
        while base.type == "member_expression" and (obj := base.child_by_field_name("object")):
            base = obj
        # Both the router and the controller object must be parameters of
        # the same function assigned directly to the real module.exports.
        first = self.index.declaration(receiver, node_text(receiver), ordered=False)
        other = self.index.declaration(base, node_text(base), ordered=False)
        params = first.parent if first else None
        if not params or params.type != "formal_parameters" or params.named_children[0] != first:
            return False
        if not other or other == first or other.parent != params:
            return False
        assignment = params.parent.parent if params.parent else None
        if not assignment or assignment.type != "assignment_expression":
            return False
        left = assignment.child_by_field_name("left")
        module = left.child_by_field_name("object") if left else None
        return bool(
            left
            and left.text == b"module.exports"
            and module
            and self.value(module).kind == "module"
        )


def _returned_callback(factory: Node) -> _Value:
    """Accept one direct callback return from a local synchronous factory."""
    if factory.type not in {"function_declaration", "function_expression", "arrow_function"}:
        return _UNKNOWN
    body = factory.child_by_field_name("body")
    if body is None or factory.has_error or any(c.type == "async" for c in factory.children):
        return _UNKNOWN
    if body.type == "statement_block":
        statements = [n for n in body.named_children if not n.is_extra]
        if (
            not statements
            or statements[-1].type != "return_statement"
            or any(
                n.type
                not in {"lexical_declaration", "variable_declaration", "expression_statement"}
                for n in statements[:-1]
            )
        ):
            return _UNKNOWN
        values = [n for n in statements[-1].named_children if not n.is_extra]
        if len(values) != 1:
            return _UNKNOWN
        body = values[0]
    result = unwrap_callable(body)
    if result.type in {"arrow_function", "function_expression"}:
        return _Value("handler", result)
    return _UNKNOWN


def _typed_worker(obj: Node) -> bool:
    parent = obj.parent
    if parent is None:
        return False
    if parent.type in {"as_expression", "satisfies_expression"}:
        annotation = parent.named_children[-1]
    elif parent.type == "variable_declarator":
        annotation = parent.child_by_field_name("type")
    else:
        return False
    return bool(annotation and re.match(r"(?::\s*)?ExportedHandler\b", node_text(annotation)))


def _worker_parameters(event: str, value: _Value) -> bool:
    """Distinguish worker conventions from ordinary loggers and clients."""
    if value.kind != "handler" or value.node is None:
        return False
    params = value.node.child_by_field_name("parameters")
    single = value.node.child_by_field_name("parameter")
    args = [p for p in params.named_children if not p.is_extra] if params else []
    if single:
        args = [single]
    return bool(
        event == "fetch"
        and args
        and re.match(r"_?req(?:uest)?\b|\w+\s*:\s*Request\b", node_text(args[0]))
        or len(args) >= 2
        and re.match(r"_?env\b", node_text(args[1]))
        or len(args) >= 3
        and re.match(r"_?ctx\b|\w+\s*:\s*ExecutionContext\b", node_text(args[2]))
    )


def _elysia_route(method: str, args: list[Node]) -> _Route | None:
    if method not in _METHODS | {"route"}:
        return None
    offset = 1 if method == "route" else 0
    if len(args) < offset + 2 or any(c.type == "spread_element" for c in args[: offset + 2]):
        return None
    verb = (string_literal(args[0]) or "dynamic") if offset else method.upper()
    return _Route("elysia", verb, args[offset], [args[offset + 1]])


def _fastify_route(method: str, args: list[Node]) -> _Route | None:
    if method == "route" and len(args) == 1:
        fields = object_fields(args[0])
        if {"url", "method", "handler"} <= fields.keys():
            verb = string_literal(fields["method"]) or "dynamic"
            return _Route("fastify", verb, fields["url"], [fields["handler"]])
    if method in _METHODS and len(args) in {2, 3}:
        # The optional second argument is an options object, never a second callback.
        handler = args[-1]
        if len(args) == 2 and unwrap_callable(handler).type == "object":
            fields = object_fields(handler)
            if "handler" not in fields:
                return None
            handler = fields["handler"]
        return _Route("fastify", method.upper(), args[0], [handler])
    return None


def _serve(runtime: str, args: list[Node]) -> _Route | None:
    if runtime == "deno" and len(args) <= 2:
        return _Route("deno", "ALL", None, [args[-1]])
    if runtime == "bun" and len(args) == 1:
        fields = object_fields(args[0])
        if "fetch" in fields:
            return _Route("bun", "ALL", None, [fields["fetch"]])
    return None


def _registration_callee(call: Node) -> Node | None:
    """Keep the original call site while looking through syntax-only wrappers."""
    function = call.child_by_field_name("function")
    return unwrap_callable(function) if function is not None and not function.has_error else None


def _member(call: Node) -> tuple[Node, str] | None:
    function = _registration_callee(call)
    if function is None or function.type != "member_expression":
        return None
    receiver = function.child_by_field_name("object")
    member = function.child_by_field_name("property")
    if receiver is None or member is None or member.type != "property_identifier":
        return None
    return receiver, node_text(member)


_NEST_PACKAGE = {
    **dict.fromkeys(
        ("Get", "Post", "Put", "Delete", "Patch", "Options", "Head", "All", "Sse"), "@nestjs/common"
    ),
    "SubscribeMessage": "@nestjs/websockets",
    "MessagePattern": "@nestjs/microservices",
    "EventPattern": "@nestjs/microservices",
}
_NEST_MARKER = re.compile(r"^@\s*([\w$]+)(?:\s*\.\s*([\w$]+))?\s*\(")


class NestBindings:
    """Resolve the package export behind a NestJS method decorator."""

    def __init__(self, root: Node) -> None:
        self.index = ScopeIndex(
            root,
            _SCOPES,
            _FIELDS
            + (
                ("abstract_class_declaration", "name"),
                ("enum_declaration", "name"),
                ("internal_module", "name"),
                ("function_signature", "name"),
                ("import_require_clause", "name"),
                ("import_alias", "name"),
            ),
        )
        self.imports: dict[str, tuple[str, str] | None] = {}
        for local, package, exported, type_only in _import_specifiers(root):
            self.imports[local] = (
                None if type_only or local in self.imports else (package, exported)
            )

    def resolve(self, method: Node, marker: str) -> str | None:
        match = _NEST_MARKER.match(marker)
        # The method's own parameters are not in scope at decorator evaluation.
        body = method.parent
        if match is None or body is None or body.type != "class_body":
            return None
        name, member = match.groups()
        local = self.index.declaration(body, name, ordered=False)
        if local is not None:
            binding = self._require(local, name, body)
        elif name in self.imports:
            binding = self.imports[name]
        else:
            # Preserve the bare-name convention for snippets without a binding.
            return name if member is None and name in _NEST_PACKAGE else None
        if not binding:
            return None
        package, exported = binding
        if member is not None:
            if exported != "$namespace":
                return None
            exported = member
        return exported if _NEST_PACKAGE.get(exported) == package else None

    def _require(self, local: Node, name: str, body: Node) -> tuple[str, str] | None:
        """Allow only const bindings to a direct, unshadowed package require."""
        if (
            local.type != "variable_declarator"
            or local.end_byte > body.start_byte
            or local.parent is None
            or not any(c.type == "const" for c in local.parent.children)
            or "require" in self.imports
            or self.index.declaration(local, "require", ordered=False) is not None
        ):
            return None
        pattern = local.child_by_field_name("name")
        value = local.child_by_field_name("value")
        if pattern is None or value is None:
            return None
        exported = (
            "$namespace" if pattern.type == "identifier" else _destructured_key(pattern, name)
        )
        if value.type == "member_expression" and pattern.type == "identifier":
            member = value.child_by_field_name("property")
            value = value.child_by_field_name("object")
            if member is None or member.type != "property_identifier":
                return None
            exported = node_text(member)
        if value is None or value.type != "call_expression" or exported is None:
            return None
        function = value.child_by_field_name("function")
        args = _arguments(value)
        if function is None or node_text(function) != "require" or len(args) != 1:
            return None
        package = string_literal(args[0])
        return (package, exported) if package else None


def _import_specifiers(root: Node) -> Iterator[tuple[str, str, str, bool]]:
    """Yield each local name, package, export and type-only flag."""
    for statement in root.named_children:
        if statement.type != "import_statement":
            continue
        source = statement.child_by_field_name("source")
        clause = next((c for c in statement.named_children if c.type == "import_clause"), None)
        if source is None or clause is None:
            continue
        package = string_literal(source) or ""
        runtime = not any(child.type == "type" for child in statement.children)
        for local, exported, type_only in import_names(clause):
            yield local, package, exported, not runtime or type_only


def _imports(root: Node) -> tuple[dict[str, _Value], dict[str, str]]:
    result: dict[str, _Value] = {}
    types: dict[str, str] = {}
    seen: set[str] = set()
    for local, package, exported, type_only in _import_specifiers(root):
        if local in seen:
            types.pop(local, None)
            result[local] = _UNKNOWN
            continue
        seen.add(local)
        if receiver := _RECEIVER_TYPES.get((package, exported)):
            types[local] = receiver
        if not type_only:
            result[local] = _export(package, exported)
    # Ignore ordinary imports unless they shadow a runtime global.
    values = {
        name: value for name, value in result.items() if value != _UNKNOWN or name in _GLOBALS
    }
    return values, types


def _export(package: str, name: str) -> _Value:
    if package.startswith(("./", "../")) and name != "$namespace":
        return _Value("imported", package=package, exported=name)
    if name == "serve" and re.fullmatch(
        r"https://deno\.land/std(?:@\d+\.\d+\.\d+)?/http/(?:server|mod)\.ts", package
    ):
        return _Value("deno_serve")
    if package == "@koa/router":
        package = "koa-router"
    if package in {"node:http", "node:https"}:
        package = package.removeprefix("node:")
    if package not in _EXPORTS:
        return _UNKNOWN
    if name == "$namespace":
        return _Value("namespace", package=package)
    kind = _EXPORTS[package].get(name)
    return _Value(kind, package=package) if kind else _UNKNOWN


def _package_member(receiver: _Value, name: str) -> _Value:
    if receiver.kind in {"namespace", "factory"}:
        return _export(receiver.package, name)
    return _UNKNOWN


def _destructured(binding: Node, local: str, receiver: _Value) -> _Value:
    key = _destructured_key(binding, local)
    return _package_member(receiver, key) if key else _UNKNOWN


def _destructured_key(binding: Node, local: str) -> str | None:
    """Read only direct package members, e.g. const { Router: R } = require('express')."""
    for field in binding.named_children:
        if field.type == "shorthand_property_identifier_pattern" and node_text(field) == local:
            return local
        if field.type == "pair_pattern":
            key = field.child_by_field_name("key")
            value = field.child_by_field_name("value")
            if key is not None and value is not None and node_text(value) == local:
                return node_text(key)
    return None


def _arguments(call: Node) -> list[Node]:
    args = call.child_by_field_name("arguments")
    if args is None or args.type != "arguments":
        return []
    return [child for child in args.named_children if not child.is_extra]
