"""Recognize web registrations and Python script guards using callable bindings."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from tree_sitter import Node

from trailmark._paths import lower_suffix
from trailmark.analysis._callable_references import (
    _PHP_NAME,
    _PHP_OWNERS,
    _dotted,
    _GraphIndex,
    _php_literal,
    _PhpFile,
    _PythonImport,
    _PythonModule,
    _PythonProject,
    _Target,
)
from trailmark.analysis._entrypoint_declarations import DeclarationCache
from trailmark.analysis._framework_attributes import api_tag
from trailmark.analysis._python_decorators import (
    _SKIPPED,
    DecoratorFact,
    _string_value,
    _Value,
    expression_bindings,
    python_decorators,
)
from trailmark.models.annotations import AssetValue, EntrypointKind, EntrypointTag, TrustLevel
from trailmark.models.edges import EdgeKind
from trailmark.models.entrypoints import EntrypointEvidence
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind
from trailmark.parsers._binding_index import syntax_nodes
from trailmark.parsers._common import make_location, node_text
from trailmark.parsers._php_names import PHP_SUFFIXES, PhpDeclarations, literal_method, php_key
from trailmark.parsers.php._callables import acquisition_form, unwrap_callable

# Use resolved import and constructor paths. A method name alone says little about
# the role of its arguments (e.g. an HTTP client also has a get method).
_PYTHON_ROUTES = {
    "django.urls.path": ("Django", 1, "view"),
    "django.urls.re_path": ("Django", 1, "view"),
    "django.conf.urls.url": ("Django", 1, "view"),
    "starlette.routing.Route": ("Starlette", 1, "endpoint"),
    "starlette.routing.WebSocketRoute": ("Starlette", 1, "endpoint"),
    "starlette.applications.Starlette().add_route": ("Starlette", 1, "route"),
    "starlette.applications.Starlette().add_websocket_route": ("Starlette", 1, "route"),
    "flask.Flask().add_url_rule": ("Flask", 2, "view_func"),
    "flask.Blueprint().add_url_rule": ("Flask", 2, "view_func"),
    **{
        f"{receiver}().{method}": ("FastAPI", 1, "endpoint")
        for receiver in ("fastapi.FastAPI", "fastapi.APIRouter", "fastapi.routing.APIRouter")
        for method in ("add_api_route", "add_api_websocket_route")
    },
    **{
        f"{prefix}{method}": ("aiohttp", 2 if method == "route" else 1, "handler")
        for prefix in ("aiohttp.web.", "aiohttp.web.Application().router.add_")
        for method in ("get", "post", "put", "patch", "delete", "head", "options", "route")
    },
}
_PYTHON_ROUTE_METHODS = {route.rsplit(".", 1)[-1] for route in _PYTHON_ROUTES if "()" in route}
_DRF_GENERIC_BASES = {
    "rest_framework.generics.GenericAPIView",
    "rest_framework.viewsets.GenericViewSet",
    "rest_framework.viewsets.ModelViewSet",
    "rest_framework.viewsets.ReadOnlyModelViewSet",
}
_LARAVEL_METHODS = {"get", "post", "put", "patch", "delete", "options", "query", "any", "match"}


@dataclass(frozen=True)
class _Route:
    framework: str
    call: Node
    path: Node | None
    handler: Node
    targets: set[_Target]


def detect_python_php_entrypoints(
    graph: CodeGraph,
    declarations: DeclarationCache,
    bases: dict[str, list[str]],
    decorators: dict[str, list[DecoratorFact]],
) -> dict[str, EntrypointTag]:
    """Bind callbacks to known argument positions and guarded startup calls."""
    result: dict[str, EntrypointTag] = {}
    index = None
    python = None
    php = None
    symfony: set[str] = set()
    for unit in graph.nodes.values():
        if unit.kind != NodeKind.MODULE:
            continue
        path = unit.location.file_path
        suffix = lower_suffix(path)
        if suffix not in (".py", *PHP_SUFFIXES):
            continue
        root = declarations.syntax_root(path)
        if root is None:
            continue
        # Avoid building scope indexes in projects that don't use these frameworks.
        source = root.text or b""
        if suffix == ".py":
            web = any(
                s in source for s in (b"django", b"starlette", b"flask", b"fastapi", b"aiohttp")
            )
            guard = b"__name__" in source and b"__main__" in source
            main_module = Path(path).name == "__main__.py"
            drf = b"rest_framework" in source
            if not web and not guard and not main_module and not drf:
                continue
            index = index or _GraphIndex(graph)
            python = python or _PythonProject(index, declarations.syntax_root, strict_imports=True)
            if drf and (b"[" in source or b"*" in source):
                exports = {}
                if b"*" in source and (module := python.module(unit.id)):
                    exports = {
                        item.start_byte: names
                        for item in root.named_children
                        if (names := _wildcard_exports(module, item)) is not None
                    }
                if exports:
                    decorators[path] = python_decorators(path, root=root, star_exports=exports)
                _drf_bases(index, root, path, bases, exports)
            if (guard or main_module) and (module := python.module(unit.id)) is not None:
                if (
                    guard
                    and "__name__" not in module.root_scope.bindings
                    and "__name__" not in module.root_scope.remote
                ):
                    _record_script_calls(module, result, _guard_calls(root), guarded=True)
                if main_module:
                    _record_script_calls(module, result, _direct_calls(root), guarded=False)
            if not web:
                continue
            routes = _python_routes(python, unit.id, path, root, bases)
        else:
            source = source.lower()
            if not any(
                s in source
                for s in (b"route", b"add_action", b"add_filter", b"register_shutdown_function")
            ):
                continue
            index = index or _GraphIndex(graph)
            php = php or PhpDeclarations(graph, index.container)
            file = _PhpFile(index, php, unit.id, path, root)
            symfony.update(_symfony_methods(file, declarations))
            routes = _php_registrations(file)
        for route in routes:
            _record(graph, path, route, result)
    for owner in sorted(symfony):
        result[owner] = api_tag("Symfony Route attribute")
    if python is not None:
        _imported_view_bases(python, bases)
    return result


def _imported_view_bases(project: _PythonProject, bases: dict[str, list[str]]) -> None:
    """Recover application view bases when the scan starts inside their package."""
    index = project.index
    for edge in index.graph.edges:
        if (
            edge.kind != EdgeKind.INHERITS
            or edge.target_id in index.graph.nodes
            or not dict(edge.attributes).get("import_binding")
        ):
            continue
        module, _, name = edge.target_id.rpartition(".")
        owner = index.container.get(edge.source_id)
        if not owner or owner not in project.paths or not module:
            continue
        reference = _PythonImport(module, owner.rpartition("::")[0])
        if len(project.match(reference)) != 1:
            continue
        targets = project.module_member(reference, name, 0)
        if len(targets) == 1:
            target = next(iter(targets)).node_id
            if target and index.kind(target) == NodeKind.CLASS:
                bases.setdefault(edge.source_id, []).append(target)


def _wildcard_exports(
    module: _PythonModule, item: Node, *, reexport: bool = True
) -> set[str] | None:
    """Require a unique inspected provider with literal exports or one layer of re-exports."""
    if item.type != "import_from_statement" or not any(
        c.type == "wildcard_import" for c in item.named_children
    ):
        return None
    name = item.child_by_field_name("module_name")
    if not name or not (base := module._import_base(name)):
        return None
    reference = module._import_reference(base, relative=name.type == "relative_import")
    matches = module.project.match(reference)
    if len(matches) != 1 or not (provider := module.project.module(matches[0])):
        return None
    root = provider.root
    if root.has_error:
        return None
    statements = [s for s in root.named_children if not s.is_extra]
    if bindings := provider.root_scope.bindings.get("__all__"):
        # Multiple references can indicate reassignment, aliasing or mutation.
        assignment = bindings[0][1]
        left = assignment.child_by_field_name("left")
        value = assignment.child_by_field_name("right")
        if (
            assignment.type != "assignment"
            or not left
            or left.text != b"__all__"
            or not value
            or value.type not in {"tuple", "list"}
            or not provider._definite(assignment, root)
            or (root.text or b"").count(b"__all__") != 1
            or any(start > assignment.start_byte for start in provider.root_scope.stars)
        ):
            return None
        names = set()
        for child in value.named_children:
            if child.is_extra:
                continue
            if child.type != "string" or not (literal := _string_value(child)):
                return None
            names.add(literal)
        return names
    if reexport and statements and Path(provider.path).name == "__init__.py":
        exports = set()
        for statement in statements:
            names = _wildcard_exports(provider, statement, reexport=False)
            if names is None:
                return None
            exports.update(names)
        return exports
    return None


def _drf_bases(
    index: _GraphIndex,
    root: Node,
    path: str,
    bases: dict[str, list[str]],
    exports: dict[int, set[str]],
) -> None:
    """Refine framework bases for detection without inferring new graph edges."""
    owners: dict[Node, str] = {}
    for definition in syntax_nodes(root, frozenset({"class_definition"})):
        parents = definition.child_by_field_name("superclasses")
        if not parents or not (owner := index.unit_at(path, definition)):
            continue
        for base in parents.named_children:
            if exports and base.type in {"identifier", "attribute"}:
                owners[base] = owner
            if base.type != "subscript" or base.has_error:
                continue
            target = base.child_by_field_name("value")
            args = base.children_by_field_name("subscript")
            if target and len(args) == 1 and _dotted(args[0]):
                owners[target] = owner
    for node, value in expression_bindings(root, path, list(owners), star_exports=exports).items():
        if value.binding not in {"import_name", "import_module"} or not value.path:
            continue
        if value.path in _DRF_GENERIC_BASES or (
            node.parent
            and node.parent.type == "argument_list"
            and value.path.startswith("rest_framework.")
        ):
            parents = bases.setdefault(owners[node], [])
            if value.path not in parents:
                parents.append(value.path)


def _guard_calls(root: Node) -> Iterator[Node]:
    """Visit immediate calls in a module guard, excluding its else and nested scopes."""
    for statement in root.named_children:
        if statement.type != "if_statement":
            continue
        test = statement.child_by_field_name("condition")
        body = statement.child_by_field_name("consequence")
        while test is not None and test.type == "parenthesized_expression":
            test = test.named_child(0)
        if test is None or body is None or test.type != "comparison_operator" or test.has_error:
            continue
        operands = [n for n in test.named_children if not n.is_extra]
        if len(operands) != 2 or not any(c.type == "==" for c in test.children):
            continue
        name, literal = operands if operands[0].type == "identifier" else reversed(operands)
        if (
            name.text != b"__name__"
            or literal.type != "string"
            or _string_value(literal) != "__main__"
        ):
            continue
        yield from _direct_calls(body)


def _direct_calls(body: Node) -> Iterator[Node]:
    for child in body.named_children:
        if child.type in {"expression_statement", "raise_statement"}:
            child = child.named_child(0) or child
        if child.type == "call" and not child.has_error:
            yield child


def _record_script_calls(
    module: _PythonModule, result: dict[str, EntrypointTag], calls: Iterator[Node], *, guarded: bool
) -> None:
    graph = module.index.graph
    callees = [
        callee for call in calls if (callee := call.child_by_field_name("function")) is not None
    ]
    for callee, value in expression_bindings(module.root, module.path, callees).items():
        call = callee.parent
        if call is None:
            continue
        if (
            value.binding in {"import_name", "import_module"}
            and value.path in {"sys.exit", "asyncio.run", "builtins.SystemExit"}
        ) or (value.binding == "unbound" and callee.text == b"SystemExit"):
            argument = _python_argument(call, 0, "")
            if argument is None or argument.type != "call":
                continue
            target = argument.child_by_field_name("function")
            if target is None:
                continue
            callee = target
        targets = module.targets(callee, 0)
        if len(targets) != 1:
            continue
        node_id = next(iter(targets)).node_id
        if node_id is None or not module.index.is_callable(node_id):
            continue
        graph.add_entrypoint_evidence(
            EntrypointEvidence(
                node_id,
                "heuristic",
                "python.main_guard" if guarded else "python.main_module",
                make_location(call, module.path),
                source_id=module.module_id,
                symbol=node_text(callee)[:120],
                unresolved=("runtime_activation",)
                if guarded
                else ("runtime_activation", "module_selection"),
            )
        )
        if graph.nodes[node_id].name != "main":
            result.setdefault(
                node_id,
                EntrypointTag(
                    EntrypointKind.USER_INPUT,
                    TrustLevel.TRUSTED_INTERNAL,
                    "Python script guard" if guarded else "Python __main__.py startup",
                    AssetValue.LOW,
                ),
            )


def _record(graph: CodeGraph, path: str, route: _Route, result: dict[str, EntrypointTag]) -> None:
    ids = sorted(
        {
            target.node_id
            for target in route.targets
            if target.node_id is not None
            and graph.nodes[target.node_id].kind in {NodeKind.FUNCTION, NodeKind.METHOD}
            and dict(graph.nodes[target.node_id].attributes).get("php_visibility")
            not in {"private", "protected"}
        }
    )
    resolved = bool(ids) and len(route.targets) == 1
    for node_id in ids or [None]:
        graph.add_entrypoint_evidence(
            EntrypointEvidence(
                node_id,
                "heuristic",
                f"{route.framework.lower()}.route",
                make_location(route.call, path),
                symbol=node_text(route.handler)[:120],
                binding="resolved" if resolved else "ambiguous" if ids else "unresolved",
                details=(("framework", route.framework),),
                arguments=(node_text(route.path)[:120],) if route.path is not None else (),
                unresolved=(() if resolved else ("handler_binding",))
                + ("registrar_semantics", "runtime_activation"),
            )
        )
        if node_id is not None and resolved:
            hook = route.framework == "WordPress"
            result[node_id] = EntrypointTag(
                EntrypointKind.API,
                asset_value=AssetValue.MEDIUM if hook else AssetValue.HIGH,
                description="WordPress request hook"
                if hook
                else f"{route.framework} route handler",
            )


def _python_routes(
    project: _PythonProject, module_id: str, path: str, root: Node, bases: dict[str, list[str]]
) -> Iterator[_Route]:
    # The decorator resolver deliberately skips lambda/comprehension bindings.
    # Calls in those scopes must not inherit a shadowed registrar from outside.
    callees = []
    skip_until = -1
    for node in syntax_nodes(root, _SKIPPED | {"call"}):
        if node.start_byte < skip_until:
            continue
        if node.type in _SKIPPED:
            skip_until = node.end_byte
        elif (callee := node.child_by_field_name("function")) is not None:
            callees.append(callee)
    bindings = expression_bindings(root, path, callees)
    fields = None
    for callee, value in bindings.items():
        if value.binding in {"import_module", "import_name", "call_result"}:
            registrar = value.path
        elif value.binding == "parameter" and value.method in _PYTHON_ROUTE_METHODS:
            parts = _dotted(callee)
            if not parts or len(parts) < 3 or parts[0].text != b"self":
                continue
            module = project.module(module_id)
            if module is None or not (owner := module.receiver_method(parts[0])):
                continue
            if fields is None:
                fields = _application_fields(module, bindings, bases)
            app = fields.get((owner[1], node_text(parts[1])))
            if not app:
                continue
            registrar = ".".join([app + "()", *(node_text(p) for p in parts[2:])])
        else:
            continue
        spec = _PYTHON_ROUTES.get(registrar or "")
        call = callee.parent
        if spec is None or call is None or call.has_error:
            continue
        framework, position, keyword = spec
        handler = _python_argument(call, position, keyword)
        if handler is None or handler.type not in {"identifier", "attribute"}:
            continue
        module = project.module(module_id)
        if module is not None:
            path_name = {"Django": "route", "Flask": "rule"}.get(framework, "path")
            path_position = int(framework == "aiohttp" and position == 2)
            route_path = _python_argument(call, path_position, path_name)
            yield _Route(framework, call, route_path, handler, module.targets(handler, 0))


def _application_fields(
    module: _PythonModule, bindings: dict[Node, _Value], bases: dict[str, list[str]]
) -> dict[tuple[str, str], str | None]:
    """Recognize a single direct constructor assignment such as self.app = web.Application()."""
    fields: dict[tuple[str, str], str | None] = {}
    writes = frozenset({"assignment", "augmented_assignment", "for_statement", "delete_statement"})
    for write in syntax_nodes(module.root, writes):
        left = write.child_by_field_name("left")
        if write.type == "delete_statement" and write.named_child_count:
            left = write.named_child(0)
        parts = _dotted(left) if left and left.type == "attribute" else None
        if not parts or len(parts) != 2 or not (owner := module.receiver_method(parts[0])):
            continue
        method, class_id = owner
        key = class_id, node_text(parts[1])
        right = write.child_by_field_name("right")
        block = write.parent
        if block and block.type == "expression_statement":
            block = block.parent
        if (
            key in fields
            or write.type != "assignment"
            or not right
            or right.type != "call"
            or block != method.child_by_field_name("body")
            or not (name := method.child_by_field_name("name"))
            or name.text != b"__init__"
        ):
            fields[key] = None
            continue
        constructor = right.child_by_field_name("function")
        value = bindings.get(constructor) if constructor else None
        fields[key] = None
        if value and value.binding in {"import_name", "import_module"}:
            fields[key] = value.path
        elif value and value.node and value.node.type == "class_definition":
            app = module.index.unit_at(module.path, value.node)
            parents = bases.get(app, []) if app else []
            if len(parents) == 1:
                fields[key] = parents[0]
    return fields


def _python_argument(call: Node, position: int, keyword: str) -> Node | None:
    args = call.child_by_field_name("arguments")
    if args is None:
        return None
    for arg in args.named_children:
        if arg.type == "comment":
            continue
        if arg.type in {"list_splat", "dictionary_splat"}:
            return None
        if arg.type == "keyword_argument":
            name = arg.child_by_field_name("name")
            if name is not None and node_text(name) == keyword:
                return arg.child_by_field_name("value")
        elif position == 0:
            return arg
        else:
            position -= 1
    return None


# DeclarationCache splits grouped attributes and normalizes owned PHPDoc lines.
_PHP_ATTRIBUTE = re.compile(r"^#\[\s*([^\s(/\]#]+)")
_PHP_ANNOTATION = re.compile(r"^\*\s*@([\\\w]+)\s*\(")
_SYMFONY_ROUTES = {
    "symfony.component.routing.attribute.route",
    "symfony.component.routing.annotation.route",
}
_SENSIO_ROUTE = "sensio.bundle.frameworkextrabundle.configuration.route"


def _symfony_methods(module: _PhpFile, declarations: DeclarationCache) -> Iterator[str]:
    """Resolve route markers with the class imports visible at each method."""
    for method in syntax_nodes(module.root, frozenset({"method_declaration"})):
        owner = module.index.unit_at(module.path, method)
        if owner is None:
            continue
        for marker in declarations.decorators(module.index.graph.nodes[owner]):
            annotation = _PHP_ANNOTATION.match(marker)
            match = annotation or _PHP_ATTRIBUTE.match(marker)
            if not match:
                continue
            name = match[1]
            target = php_key(module.names.class_name(name, method))
            # Only PHPDoc can use the legacy Sensio annotation class.
            legacy = annotation is not None and target == _SENSIO_ROUTE
            # Keep the global shorthand for snippets without an import or local type.
            if (
                target in _SYMFONY_ROUTES
                or legacy
                or (
                    name == "Route"
                    and target == "route"
                    and not module.names.at(method).name
                    and "route" not in module.symbols.classes
                )
            ):
                yield owner
                break


def _php_arguments(call: Node) -> list[Node]:
    arguments = call.child_by_field_name("arguments")
    args = []
    for arg in arguments.named_children if arguments else []:
        if arg.is_extra:
            continue
        values = [child for child in arg.named_children if not child.is_extra]
        if arg.type != "argument" or len(values) != 1 or values[0].type == "variadic_unpacking":
            break
        args.append(unwrap_callable(values[0]))
    return args


def _php_registrations(module: _PhpFile) -> Iterator[_Route]:
    types = frozenset({"scoped_call_expression", "function_call_expression"})
    for call in syntax_nodes(module.root, types):
        if call.has_error:
            continue
        function = _php_function(module, call)
        if function == "register_shutdown_function" and function not in module.symbols.functions:
            _record_shutdown(module, call)
            continue
        args = _php_arguments(call)
        if len(args) < 2:
            continue
        if call.type == "scoped_call_expression":
            method = _laravel_method(module, call)
            position = 2 if method == "match" else 1
            if method not in _LARAVEL_METHODS or len(args) <= position:
                continue
            handler = args[position]
            options = _laravel_options(handler)
            if options and "uses" in options:
                handler = options["uses"]
            literal = _php_literal(handler)
            if literal and "@" in literal:
                targets = _laravel_controller(module, call, literal)
            elif literal and "::" not in literal:
                # A bare action may name an invokable class or a method on a
                # group controller. A same-named global function is insufficient.
                continue
            else:
                targets = module.invokable(handler) or module.targets(handler)
            yield _Route("Laravel", call, args[position - 1], handler, targets)
        elif function in {"add_action", "add_filter"} and (_php_literal(args[0]) or "").startswith(
            ("wp_ajax_", "admin_post_")
        ):
            yield _Route("WordPress", call, args[0], args[1], module.targets(args[1]))


def _laravel_options(node: Node) -> dict[str, Node] | None:
    """Read only explicit, unique option keys. Spreads can override prior values."""
    if node.type != "array_creation_expression":
        return None
    options = {}
    for field in node.named_children:
        if field.is_extra:
            continue
        pair = [part for part in field.named_children if not part.is_extra]
        if field.type != "array_element_initializer" or len(pair) != 2:
            return None
        key = _php_literal(pair[0])
        if not key or key in options:
            return None
        options[key] = pair[1]
    return options


def _laravel_controller(module: _PhpFile, call: Node, action: str) -> set[_Target]:
    """Bind Controller@method in the namespace of enclosing Route::group callbacks."""
    controller, _, method = action.partition("@")
    prefixes = []
    outer = call.parent
    while outer and not controller.startswith("\\"):
        if outer.type in {"anonymous_function", "arrow_function"}:
            argument = outer.parent
            arguments = argument.parent if argument and argument.type == "argument" else None
            group = arguments.parent if arguments and arguments.type == "arguments" else None
            if (
                not group
                or group.type != "scoped_call_expression"
                or _laravel_method(module, group) != "group"
            ):
                return set()
            args = _php_arguments(group)
            if len(args) != 2 or args[1] != outer or (options := _laravel_options(args[0])) is None:
                return set()
            if "namespace" in options:
                prefix = _php_literal(options["namespace"])
                if not prefix:
                    return set()
                prefixes.append(prefix)
                if prefix.startswith("\\"):
                    break
        outer = outer.parent
    name = "\\".join([*reversed(prefixes), controller])
    if not _PHP_NAME.fullmatch(f"{name}::{method}"):
        return set()
    return module._methods(module.symbols.classes.get(php_key(name), []), method, dispatch=False)


def _laravel_method(module: _PhpFile, call: Node) -> str | None:
    scope = call.child_by_field_name("scope")
    name = call.child_by_field_name("name")
    if scope is None or name is None or not literal_method(call):
        return None
    method = php_key(node_text(name))
    if method != "group" and method not in _LARAVEL_METHODS:
        return None
    facade = php_key(module.names.class_name(node_text(scope), call))
    if facade == "illuminate.support.facades.route":
        return method
    # Laravel's default global facade alias is also common in route files.
    path = Path(module.path)
    if (
        facade == "route"
        and facade not in module.symbols.classes
        and path.parent.name == "routes"
        and path.name in {"web.php", "api.php"}
    ):
        return method
    return None


def _php_function(module: _PhpFile, call: Node) -> str:
    function = call.child_by_field_name("function")
    if function is None or function.type not in {"name", "qualified_name"}:
        return ""
    name, fallback = module.names.function_name(node_text(function), call)
    if fallback and php_key(name) not in module.symbols.functions:
        name = node_text(function)
    return php_key(name)


def _record_shutdown(module: _PhpFile, call: Node) -> None:
    """First-class and partial callable expressions acquire the registrar without invoking it."""
    args = call.child_by_field_name("arguments")
    if args is None or acquisition_form(call):
        return
    first = next((arg for arg in args.named_children if not arg.is_extra), None)
    if first is None or first.type != "argument":
        return
    name = first.child_by_field_name("name")
    if name is not None and node_text(name) != "callback":
        return
    values = [child for child in first.named_children if not child.is_extra and child != name]
    if len(values) != 1 or values[0].type == "variadic_unpacking":
        return
    handler = unwrap_callable(values[0])
    graph = module.index.graph
    source = module.index.owner(call, module.path, module.module_id, _PHP_OWNERS)
    if source == module.module_id:
        body = "<template>" if lower_suffix(module.path) == ".phtml" else "<script>"
        if f"{source}:{body}" in graph.nodes:
            source = f"{source}:{body}"
    targets = module.targets(handler)
    ids = set()
    for target in targets:
        if target.node_id is None or target.dispatch:
            continue
        unit = graph.nodes[target.node_id]
        attrs = dict(unit.attributes)
        if unit.kind == NodeKind.FUNCTION or (
            unit.kind == NodeKind.METHOD
            and attrs.get("php_static")
            and attrs.get("php_visibility") == "public"
        ):
            ids.add(unit.id)
    resolved = bool(ids) and len(targets) == 1
    for node_id in sorted(ids) or [None]:
        graph.add_entrypoint_evidence(
            EntrypointEvidence(
                node_id,
                "reference",
                "php.register_shutdown_function",
                make_location(call, module.path),
                source_id=source,
                symbol=node_text(handler)[:120],
                binding="resolved" if resolved else "ambiguous" if ids else "unresolved",
                unresolved=(() if resolved else ("callback_binding",))
                + ("invocation_context", "callback_execution"),
            )
        )
