"""Discover registered handlers without synthesizing calls from registrations."""

from __future__ import annotations

import dataclasses
import re
import stat
from collections.abc import Iterator
from functools import cache
from pathlib import Path

from tree_sitter import Node

from trailmark._paths import lower_suffix
from trailmark.analysis._entrypoint_declarations import DeclarationCache
from trailmark.analysis._framework_attributes import api_tag
from trailmark.analysis._go_http import HandlerAliases, package_type, type_switch_alias, ungroup
from trailmark.models.annotations import AssetValue, EntrypointKind, EntrypointTag, TrustLevel
from trailmark.models.entrypoints import EntrypointEvidence
from trailmark.models.graph import CodeGraph, source_manifests
from trailmark.models.nodes import NodeKind
from trailmark.parsers._binding_index import ScopeIndex, pattern_names, syntax_nodes
from trailmark.parsers._common import make_location, node_text
from trailmark.parsers.go.parser import _RECEIVER_BINDINGS, _RECEIVER_SCOPES
from trailmark.parsers.rust._contract_syntax import _local_patterns
from trailmark.parsers.rust._scopes import _use_paths


@dataclasses.dataclass(frozen=True)
class _Registration:
    site: Node
    framework: str
    method: str
    handler: Node
    path: Node | None
    targets: list[str]


type _GoTargets = dict[tuple[str, str], list[str]]
type _RustTargets = dict[tuple[int, int | None], str]
type _RustFiles = dict[tuple[Path, str], list[str]]


@dataclasses.dataclass
class _GoPackage:
    name: str
    targets: _GoTargets = dataclasses.field(default_factory=dict)
    wrappers: set[tuple[str, str]] = dataclasses.field(default_factory=set)


type _GoImports = dict[str, _GoPackage | None]


def detect_go_rust_entrypoints(
    graph: CodeGraph, declarations: DeclarationCache
) -> dict[str, EntrypointTag]:
    """Resolve registered Go package members and Rust module functions."""
    packages: dict[tuple[Path, str], _GoPackage] = {}
    go: dict[str, _GoPackage] = {}
    rust: dict[str, _RustTargets] = {}
    rust_files: _RustFiles = {}
    nonstandard_modules: set[Path] = set()
    adapters: set[tuple[Path, str]] = set()
    for unit in graph.nodes.values():
        if unit.kind not in {NodeKind.MODULE, NodeKind.METHOD, NodeKind.FUNCTION}:
            continue
        location = unit.location
        path = location.file_path
        extension = lower_suffix(path)
        if extension == ".go":
            attributes = dict(unit.attributes)
            package = str(attributes.get("go_package") or path)
            go[path] = packages.setdefault((Path(path).parent, package), _GoPackage(package))
            if unit.kind in {NodeKind.FUNCTION, NodeKind.METHOD}:
                receiver = (
                    path
                    if unit.name.startswith("$lambda@")
                    else str(attributes.get("go_receiver") or "")
                )
                go[path].targets.setdefault((receiver, unit.name), []).append(unit.id)
        elif extension == ".rs":
            positions = rust.setdefault(path, {})
            if unit.kind == NodeKind.FUNCTION:
                positions[location.start_line, location.start_col] = unit.id
                if unit.name.startswith("$lambda@"):
                    continue
                decl = declarations.declaration(unit)
                if decl and decl.parent == declarations.syntax_root(path):
                    rust_files.setdefault((Path(path), unit.name), []).append(unit.id)

    modules = _go_modules(graph, packages) if len(packages) > 1 else {}
    go_bindings = {}
    for path, package_info in go.items():
        if root := declarations.syntax_root(path):
            imports, dependencies = _go_imports(root, modules.get(Path(path).parent, {}))
            go_bindings[path] = imports, dependencies
            if "net/http" in imports.values():
                package_info.wrappers.update(_go_http_wrappers(root, imports))

    for path in rust:
        if root := declarations.syntax_root(path):
            nonstandard_modules.update(_rust_nonstandard_modules(root, Path(path)))
            adapters.update((Path(path), name) for name in _actix_adapters(root))
    result: dict[str, EntrypointTag] = {}
    for path in (*go, *rust):
        root = declarations.syntax_root(path)
        if root is None:
            continue
        if path in go:
            imports, dependencies = go_bindings[path]
            if "context" in imports.values():
                for target in _go_unary_handlers(root, imports, go[path].targets):
                    result[target] = api_tag("Go gRPC unary method")
            registrations = _go_registrations(root, path, imports, go[path], dependencies)
        else:
            registrations = _rust_routes(
                root, Path(path), rust[path], rust_files, adapters, nonstandard_modules
            )
        for match in registrations:
            command = match.framework == "cobra"
            rule = (
                "cobra.command"
                if command
                else "go.route"
                if path in go
                else f"{match.framework}.route"
            )
            resolved = len(match.targets) == 1
            for target in match.targets or [None]:
                graph.add_entrypoint_evidence(
                    EntrypointEvidence(
                        target,
                        "heuristic",
                        rule,
                        make_location(match.site, path),
                        symbol=node_text(match.handler)[:120],
                        binding="resolved" if resolved else "ambiguous" if target else "unresolved",
                        details=(("framework", match.framework), ("method", match.method)),
                        arguments=(node_text(match.path)[:120],) if match.path else (),
                        unresolved=(() if resolved else ("handler_binding",))
                        + ("registrar_semantics", "runtime_activation"),
                    )
                )
            if resolved:
                result[match.targets[0]] = EntrypointTag(
                    kind=EntrypointKind.USER_INPUT if command else EntrypointKind.API,
                    trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
                    asset_value=AssetValue.MEDIUM if command else AssetValue.HIGH,
                    description=(
                        "Go Cobra command"
                        if command
                        else "Go HTTP handler (net/http or router DSL)"
                        if path in go
                        else f"Rust {match.framework} HTTP handler"
                    ),
                )
    return result


def _named(node: Node | None) -> list[Node]:
    return [c for c in node.named_children if not c.is_extra] if node else []


def _field(node: Node, field: str) -> str:
    child = node.child_by_field_name(field)
    return node_text(child) if child else ""


_GO_PACKAGES = {
    "context": "context",
    "net/http": "net/http",
    "github.com/gin-gonic/gin": "gin",
    "github.com/go-chi/chi": "chi",
    "github.com/labstack/echo": "echo",
    "github.com/gofiber/fiber": "fiber",
    "github.com/gorilla/mux": "mux",
    "github.com/spf13/cobra": "cobra",
}
_GO_ROUTERS = {
    "net/http": {"ServeMux", "NewServeMux", "DefaultServeMux"},
    "gin": {"Engine", "RouterGroup", "IRoutes", "IRouter", "Default", "New"},
    "echo": {"Echo", "Group", "New"},
    "fiber": {"App", "Group", "Router", "New"},
    "chi": {"Router", "Mux", "NewRouter", "NewMux"},
    "mux": {"Router", "NewRouter"},
}
_VERBS = frozenset({"get", "post", "put", "patch", "delete", "head", "options", "trace", "connect"})
_GO_METHODS = {
    "net/http": {"HandleFunc", "Handle"},
    "mux": {"HandleFunc", "Handle"},
    "gin": {verb.upper() for verb in _VERBS} | {"Any"},
    "echo": {verb.upper() for verb in _VERBS} | {"Any"},
    "chi": {verb.title() for verb in _VERBS} | {"Handle", "HandleFunc"},
    "fiber": {verb.title() for verb in _VERBS} | {"All"},
}


def _go_module_name(folder: Path) -> str | None:
    """Return None for an absent file. An unreadable module blocks parent lookup."""
    manifest = folder / "go.mod"
    try:
        if not stat.S_ISREG(manifest.lstat().st_mode):
            return ""
        with manifest.open("rb") as stream:
            data = stream.read(1_048_577)
    except FileNotFoundError:
        return None
    except OSError:
        return ""
    if len(data) > 1_048_576:
        return ""
    directives = (line.split(b"//", 1)[0].split() for line in data.splitlines())
    names = [parts[1:] for parts in directives if parts[:1] == [b"module"]]
    if len(names) != 1 or len(names[0]) != 1:
        return ""
    name = names[0][0]
    if any(part in {b".", b".."} for part in name.split(b"/")):
        return ""
    if re.fullmatch(rb"[A-Za-z0-9_.~+-]+(?:/[A-Za-z0-9_.~+-]+)*", name):
        return name.decode("ascii")
    return ""


def _go_modules(
    graph: CodeGraph, packages: dict[tuple[Path, str], _GoPackage]
) -> dict[Path, _GoImports]:
    """Only index inspected packages inside the same selected Go module."""
    manifests = source_manifests(graph)
    roots = {
        Path(str(root["path"])).absolute()
        for manifest in manifests
        if isinstance(items := manifest.get("roots"), list)
        for root in items
        if isinstance(root, dict) and root.get("path")
    }
    if not manifests and graph.root_path:
        roots.add(Path(graph.root_path).absolute())
    module_name = cache(_go_module_name)
    by_module: dict[Path, _GoImports] = {}
    by_directory = {}
    for (folder, _), package in packages.items():
        directory = folder.absolute()
        parents = (directory, *directory.parents)
        boundary = next((p for p in parents if p in roots), None)
        if not boundary:
            continue
        for base in parents:
            prefix = module_name(base)
            if prefix is not None or base == boundary:
                break
        if not prefix:
            continue
        index = by_module.setdefault(base, {})
        by_directory[folder] = index
        path = "/".join((prefix, *directory.relative_to(base).parts))
        if package.name != "main" and not package.name.endswith("_test"):
            index[path] = package if path not in index else None
    return by_directory


def _go_imports(root: Node, packages: _GoImports) -> tuple[dict[str, str], _GoImports]:
    result = {}
    dependencies: _GoImports = {}
    for item in root.named_children:
        if item.type != "import_declaration":
            continue
        for spec in syntax_nodes(item, frozenset({"import_spec"})):
            path = _field(spec, "path").strip('"`')
            local = packages.get(path)
            base, _, version = path.rpartition("/v")
            if version.isdigit():
                path = base
            name = _field(spec, "name") or (local.name if local else path.rsplit("/", 1)[-1])
            if name not in {"_", "."}:
                dependencies[name] = local if name not in result else None
                result[name] = _GO_PACKAGES.get(path, "") if name not in result else ""
    return result, dependencies


def _go_struct_fields(root: Node) -> Iterator[tuple[str, Node]]:
    """Only package-level types can own methods."""
    for declaration in root.named_children:
        if declaration.type != "type_declaration":
            continue
        for spec in declaration.named_children:
            body = spec.child_by_field_name("type")
            if not body or body.type != "struct_type":
                continue
            owner = _field(spec, "name")
            for fields in _named(body):
                for field in _named(fields):
                    yield owner, field


def _message_package(parameter: Node) -> str:
    pointer = parameter.child_by_field_name("type")
    if pointer and pointer.type == "pointer_type" and (message := pointer.named_child(0)):
        return _field(message, "package")
    return ""


def _go_unary_handlers(root: Node, imports: dict[str, str], targets: _GoTargets) -> Iterator[str]:
    """Match exported unary signatures on structs embedding a generated server stub."""
    services: dict[str, set[str]] = {}
    for owner, field in _go_struct_fields(root):
        stub = field.child_by_field_name("type")
        if (
            stub
            and not field.children_by_field_name("name")
            and re.fullmatch(r"Unimplemented\w+Server", _field(stub, "name"))
            and (package := _field(stub, "package")) in imports
        ):
            services.setdefault(owner, set()).add(package)
    if not services:
        return
    for method in root.named_children:
        if method.type != "method_declaration":
            continue
        name = _field(method, "name")
        receiver = _named(method.child_by_field_name("receiver"))
        if len(receiver) != 1 or not name[:1].isupper():
            continue
        owner = _field(receiver[0], "type").removeprefix("*")
        candidates = targets.get((owner, name), [])
        if owner not in services or len(candidates) != 1:
            continue
        params = _named(method.child_by_field_name("parameters"))
        results = _named(method.child_by_field_name("result"))
        if len(params) != 2 or len(results) != 2:
            continue
        if any(len(p.children_by_field_name("name")) > 1 for p in params + results):
            continue
        context = params[0].child_by_field_name("type")
        if (
            not context
            or _field(context, "name") != "Context"
            or imports.get(_field(context, "package")) != "context"
            or _field(results[1], "type") != "error"
        ):
            continue
        messages = {_message_package(params[1]), _message_package(results[0])}
        if messages <= imports.keys() and messages & services[owner]:
            yield candidates[0]


def _single_expression(declaration: Node, *kinds: str) -> Node | None:
    """Require exactly one statement with an unambiguous expression."""
    node = declaration.child_by_field_name("body")
    for kind in ("statement_list", *kinds):
        children = _named(node)
        if len(children) != 1 or children[0].type != kind:
            return None
        node = children[0]
    return node


def _returned_callback(declaration: Node) -> Node | None:
    return _single_expression(declaration, "return_statement", "expression_list", "func_literal")


def _go_http_wrappers(root: Node, imports: dict[str, str]) -> Iterator[tuple[str, str]]:
    """Recognize methods returning a closure that forwards the HandlerFunc argument."""
    for item in root.named_children:
        if item.type != "method_declaration":
            continue
        result = item.child_by_field_name("result")
        if (
            not result
            or _field(result, "name") != "HandlerFunc"
            or imports.get(_field(result, "package")) != "net/http"
        ):
            continue
        params = _named(item.child_by_field_name("parameters"))
        receiver = _named(item.child_by_field_name("receiver"))
        if len(receiver) != 1 or len(params) != 1 or _field(params[0], "type") != node_text(result):
            continue
        names = params[0].children_by_field_name("name")
        closure = _returned_callback(item)
        if len(names) != 1 or not closure:
            continue
        call = _single_expression(closure, "expression_statement", "call_expression")
        if not call:
            continue
        # The returned function must forward the request and response along
        # with the original handler in the same call, without shadowing it.
        required = {
            node_text(name)
            for param in _named(closure.child_by_field_name("parameters"))
            for name in param.children_by_field_name("name")
        } | {node_text(names[0])}
        forwarded = {node_text(arg) for arg in _named(call.child_by_field_name("arguments"))}
        if len(required) == 3 and required <= forwarded | {_field(call, "function")}:
            yield _field(receiver[0], "type").removeprefix("*"), _field(item, "name")


def _go_registrations(
    root: Node, path: str, imports: dict[str, str], package: _GoPackage, dependencies: _GoImports
) -> Iterator[_Registration]:
    if not any(package and package != "context" for package in imports.values()):
        return
    routes = _GoRoutes(root, path, imports, package, dependencies)
    for node in syntax_nodes(root, frozenset({"call_expression", "composite_literal"})):
        if node.type == "call_expression":
            yield from routes.http(node)
        elif routes.router(node.child_by_field_name("type")) == "cobra":
            for entry in _named(node.child_by_field_name("body")):
                key = _field(entry, "key")
                values = _named(entry.child_by_field_name("value"))
                if key in {"Run", "RunE"} and len(values) == 1:
                    yield _Registration(
                        entry, "cobra", key, values[0], None, routes.command(values[0])
                    )


class _GoRoutes:
    """Identify routers by imports, local constructors or declared receiver types."""

    def __init__(
        self,
        root: Node,
        path: str,
        imports: dict[str, str],
        package: _GoPackage,
        dependencies: _GoImports,
    ) -> None:
        self.path = path
        self.imports = imports
        self.targets = package.targets
        self.wrappers = package.wrappers
        self.root = root
        self.dependencies = dependencies
        self.scope = ScopeIndex(
            root,
            _RECEIVER_SCOPES | {"function_declaration", "source_file"},
            (
                *_RECEIVER_BINDINGS,
                ("assignment_statement", "left"),
                ("type_parameter_declaration", "name"),
            ),
        )
        self.aliases = HandlerAliases(root, self.scope)
        self.fields: dict[tuple[str, str], str] = {}
        self.embedded: dict[str, str] = {}
        for owner, field in _go_struct_fields(root):
            router = self.router(field.child_by_field_name("type"))
            if router:
                if not field.child_by_field_name("name"):
                    self.embedded[owner] = router if owner not in self.embedded else ""
                for name in field.children_by_field_name("name"):
                    self.fields[owner, node_text(name)] = router
        self.factories = {}
        if "cobra" in imports.values():
            for item in root.named_children:
                if (
                    item.type == "function_declaration"
                    and (result := item.child_by_field_name("result"))
                    and result.type == "function_type"
                    and (callback := _returned_callback(item))
                ):
                    self.factories[_field(item, "name")] = callback

    def package(self, node: Node | None) -> str:
        if node is None or node.type not in {"identifier", "package_identifier"}:
            return ""
        name = node_text(node)
        package = self.imports.get(name, "")
        if package and (
            self.scope.declaration(node, name, ordered=True) or type_switch_alias(node)
        ):
            return ""
        return package

    def declared_value(self, node: Node, *, router: bool = False) -> Node | None:
        if type_switch_alias(node):
            return None
        name = node_text(node)
        decl = self.scope.declaration(node, name, ordered=True)
        if router and (decl is None or decl.type == "assignment_statement"):
            # An assignment invalidates a value, but cannot change an explicit
            # receiver type. Respect local shadows before checking file scope.
            for _ in range(32):
                if decl is None:
                    decl = self.scope.declaration(self.root, name, ordered=False)
                    break
                if decl.type != "assignment_statement":
                    break
                decl = self.scope.declaration(decl, name, ordered=True)
            if decl and decl.type in {"var_spec", "parameter_declaration"}:
                return decl.child_by_field_name("type")
            return None
        if decl is None:
            return None
        if typ := decl.child_by_field_name("type"):
            return typ
        if (
            decl.type == "short_var_declaration"
            and len(_named(decl.child_by_field_name("left"))) == 1
        ):
            values = _named(decl.child_by_field_name("right"))
        elif decl.type == "var_spec" and len(decl.children_by_field_name("name")) == 1:
            values = _named(decl.child_by_field_name("value"))
        else:
            return None
        return values[0] if len(values) == 1 else None

    def router(self, node: Node | None, depth: int = 0) -> str:
        if node is None or depth >= 32:
            return ""
        node = ungroup(node)
        if node.type == "identifier":
            return self.router(self.declared_value(node, router=True), depth + 1)
        if node.type == "pointer_type":
            return self.router(node.named_child(0), depth + 1)
        if node.type == "qualified_type":
            package = self.package(node.child_by_field_name("package"))
            name = _field(node, "name")
            if package == "cobra" and name == "Command":
                return package
        else:
            selector = (
                node.child_by_field_name("function") if node.type == "call_expression" else node
            )
            if selector is None or selector.type != "selector_expression":
                return ""
            receiver = selector.child_by_field_name("operand")
            name = _field(selector, "field")
            package = self.package(receiver)
            if not package and node.type == "selector_expression" and receiver:
                return self.fields.get((self.receiver_type(receiver), name), "")
            if not package and name in {"Group", "With"}:
                return self.router(receiver, depth + 1)
        return package if name in _GO_ROUTERS.get(package, ()) else ""

    def receiver_type(self, node: Node) -> str:
        node = ungroup(node)
        value = self.declared_value(node) if node.type == "identifier" else node
        if value:
            value = ungroup(value)
        if value and value.type == "unary_expression":
            value = value.child_by_field_name("operand")
        if value and value.type == "composite_literal":
            value = value.child_by_field_name("type")
        if value and value.type == "pointer_type":
            value = value.named_child(0)
        return package_type(self.scope, value) if value and value.type == "type_identifier" else ""

    def bind(self, node: Node) -> list[str]:
        if node.type == "func_literal":
            name = f"$lambda@{node.start_point.row + 1}_{node.start_point.column}"
            return self.targets.get((self.path, name), [])
        if node.type == "identifier":
            name = node_text(node)
            if name not in self.imports and not self.scope.declaration(node, name, ordered=True):
                return self.targets.get(("", name), [])
        if node.type == "selector_expression":
            receiver = node.child_by_field_name("operand")
            if receiver and (typ := self.receiver_type(receiver)):
                return self.targets.get((typ, _field(node, "field")), [])
            if receiver and receiver.type == "identifier":
                alias = node_text(receiver)
                name = _field(node, "field")
                if (
                    name[:1].isupper()
                    and (package := self.dependencies.get(alias))
                    and not type_switch_alias(receiver)
                    and not self.scope.declaration(receiver, alias, ordered=True)
                ):
                    return package.targets.get(("", name), [])
        return []

    def command(self, node: Node) -> list[str]:
        if node.type == "call_expression" and (fn := node.child_by_field_name("function")):
            callback = self.factories.get(node_text(fn))
            if callback and len(self.bind(fn)) == 1:
                return self.bind(callback)
        return self.bind(node)

    def unwrap(self, handler: Node) -> Node:
        wrapper = handler.child_by_field_name("function")
        values = _named(handler.child_by_field_name("arguments"))
        if not wrapper or len(values) != 1 or wrapper.type != "selector_expression":
            return handler
        receiver = wrapper.child_by_field_name("operand")
        if not receiver:
            return handler
        method = _field(wrapper, "field")
        if method == "HandlerFunc" and self.package(receiver) == "net/http":
            return values[0]
        key = self.receiver_type(receiver), method
        if key in self.wrappers and len(self.targets.get(key, [])) == 1:
            return values[0]
        # Middleware can take an explicitly converted http.HandlerFunc.
        # Only peel one method call above the standard conversion.
        inner = values[0].child_by_field_name("function")
        if (
            inner
            and _field(inner, "field") == "HandlerFunc"
            and self.package(inner.child_by_field_name("operand")) == "net/http"
            and receiver.type == "identifier"
            and (typ := self.declared_value(receiver))
            and typ.type in {"type_identifier", "qualified_type", "pointer_type"}
        ):
            arguments = _named(values[0].child_by_field_name("arguments"))
            if len(arguments) == 1:
                return arguments[0]
        return handler

    def http_targets(self, value: Node) -> list[str]:
        if value.type != "identifier":
            return self.bind(value)
        if type_switch_alias(value):
            return []
        declaration = self.scope.declaration(value, node_text(value), ordered=True)
        if not declaration:
            return self.bind(value)
        if typ := declaration.child_by_field_name("type"):
            # Arbitrary named function types can mutate through pointer methods.
            package = self.package(typ.child_by_field_name("package"))
            if typ.type != "function_type" and (package, _field(typ, "name")) not in {
                ("net/http", "HandlerFunc"),
                ("gin", "HandlerFunc"),
                ("echo", "HandlerFunc"),
                ("fiber", "Handler"),
            }:
                return []
        alias = self.aliases.initializer(declaration)
        return self.bind(alias) if alias and not type_switch_alias(alias) else []

    def http(self, call: Node) -> Iterator[_Registration]:
        selector = call.child_by_field_name("function")
        if not selector or (selector := ungroup(selector)).type != "selector_expression":
            return
        method = _field(selector, "field")
        receiver = selector.child_by_field_name("operand")
        if receiver:
            receiver = ungroup(receiver)
        framework = self.package(receiver)
        if framework != "net/http":
            framework = self.router(receiver)
        if not framework and receiver and self.embedded:
            owner = self.receiver_type(receiver)
            if (owner, method) not in self.targets:
                framework = self.embedded.get(owner, "")
        if method not in _GO_METHODS.get(framework, ()):
            return
        arguments = _named(call.child_by_field_name("arguments"))
        if len(arguments) < 2:
            return
        # Echo takes middleware after the handler, Gin and Fiber take it first.
        handler = arguments[-1] if framework in {"gin", "fiber"} else arguments[1]
        value = ungroup(handler)
        if method == "Handle" and value.type == "call_expression":
            inner = self.unwrap(value)
            if inner != value:
                handler = inner
                value = ungroup(inner)
        targets = self.http_targets(value)
        if method == "Handle" and (typ := self.receiver_type(value)):
            targets = self.targets.get((typ, "ServeHTTP"), [])
        yield _Registration(call, framework, method, handler, arguments[0], targets)


def _rust_module(node: Node) -> Node:
    """Resolve unqualified names within the innermost Rust module."""
    while node.parent is not None:
        if node.type == "declaration_list" and node.parent.type == "mod_item":
            break
        node = node.parent
    return node


def _rust_target_directory(directory: Path) -> bool:
    """Identify Cargo's conventional directories of independent targets."""
    return directory.parts[-2:] == ("src", "bin") or (
        directory.name in {"examples", "tests", "benches"} and directory.parent.name != "src"
    )


def _rust_crate_root(file: Path) -> bool:
    return file.name in {"main.rs", "lib.rs"} or (
        file.name != "mod.rs" and _rust_target_directory(file.parent)
    )


def _rust_module_directory(file: Path) -> Path:
    if file.name == "mod.rs" or _rust_crate_root(file):
        return file.parent
    return file.with_suffix("")


def _rust_nonstandard_modules(root: Node, file: Path) -> Iterator[Path]:
    """Block conventional file lookup for inline modules and path overrides."""
    directory = _rust_module_directory(file)
    override = False
    for item in _named(root):
        if item.type == "attribute_item":
            for attr in _named(item):
                parts = _named(attr)
                if parts and (
                    parts[0].text == b"path"
                    or parts[0].text == b"cfg_attr"
                    and any(
                        n.text == b"path" for n in syntax_nodes(attr, frozenset({"identifier"}))
                    )
                ):
                    override = True
            continue
        if item.type == "mod_item" and (override or item.child_by_field_name("body")):
            yield directory / _field(item, "name")
        override = False


def _rust_imports(module: Node) -> dict[str, tuple[str, ...]]:
    imports: dict[str, tuple[str, ...]] = {}
    for item in module.named_children:
        if item.type == "mod_item":
            name = _field(item, "name")
            imports[name] = () if item.child_by_field_name("body") else ("self", name)
        if item.type == "use_declaration" and (arg := item.child_by_field_name("argument")):
            for path, name in _use_paths(arg):
                if len(path) > 1 and path[-1] == "self":
                    if name == "self":
                        name = path[-2]
                    path = path[:-1]
                imports[name] = () if name in imports else path
    return imports


def _actix_adapters(root: Node) -> Iterator[str]:
    """Only unwrap a tuple struct whose Actix Handler impl calls its sole field."""
    tuples = {
        _field(item, "name")
        for item in root.named_children
        if item.type == "struct_item"
        and (fields := item.child_by_field_name("body"))
        and fields.type == "ordered_field_declaration_list"
        and len(fields.children_by_field_name("type")) == 1
    }
    if not tuples:
        return
    imports = _rust_imports(root)
    for item in root.named_children:
        if item.type != "impl_item" or not (trait := item.child_by_field_name("trait")):
            continue
        receiver = item.child_by_field_name("type")
        if not receiver or _field(receiver, "type") not in tuples:
            continue
        head, *tail = _field(trait, "type").split("::")
        if imports.get(head, (head,)) + tuple(tail) != ("actix_web", "Handler"):
            continue
        for member in _named(item.child_by_field_name("body")):
            if member.type != "function_item" or _field(member, "name") != "call":
                continue
            body = _named(member.child_by_field_name("body"))
            if len(body) == 1 and _field(body[0], "function") == "self.0.call":
                yield _field(receiver, "type")


def _rust_expression(node: Node) -> Node:
    """Look through grouping without changing the source node kept for evidence."""
    while node.type == "parenthesized_expression" and not node.has_error:
        node = next(child for child in node.named_children if not child.is_extra)
    return node


def _rust_spellings(name: str) -> tuple[str, str]:
    """The raw identifier prefix is not part of the name."""
    name = name.removeprefix("r#")
    return name, f"r#{name}"


def _let_value(scope: ScopeIndex, node: Node) -> Node | None:
    spellings = _rust_spellings(node_text(node))
    binding = max(
        (decl for name in spellings if (decl := scope.declaration(node, name, ordered=True))),
        key=lambda decl: decl.start_byte,
        default=None,
    )
    if (
        binding
        and binding.type == "let_declaration"
        and _field(binding, "pattern") in spellings
        and not any(c.type == "mutable_specifier" for c in binding.named_children)
    ):
        return binding.child_by_field_name("value")
    return None


class _RustModule:
    def __init__(
        self,
        module: Node,
        targets: _RustTargets,
        scope: ScopeIndex,
        file: Path,
        files: _RustFiles,
        nonstandard_modules: set[Path],
    ) -> None:
        self.file = file
        self.files = files
        self.nonstandard_modules = nonstandard_modules
        self.targets = targets
        self.module = module
        self.scope = scope
        self.local_items: dict[Node, set[str]] = {}
        self.imports = _rust_imports(module)
        self.functions: dict[str, list[str]] = {}
        for item in module.named_children:
            if item.type == "function_item":
                target = targets.get((item.start_point.row + 1, item.start_point.column))
                if target:
                    self.functions.setdefault(_field(item, "name"), []).append(target)

    def _shadowed(self, node: Node, name: str, *, since: Node | None = None) -> bool:
        spellings = _rust_spellings(name)
        if since is None and any(self.scope.declaration(node, n, ordered=True) for n in spellings):
            return True
        # A block's imports and items apply even before their declaration.
        child = node
        while (parent := child.parent) and parent != self.module:
            if since is not None:
                if parent.start_byte < since.start_byte:
                    break
                if parent.type == "function_item":
                    return True
            if any(
                not pattern_names(p).isdisjoint(spellings)
                for p in _local_patterns(parent, child, node.start_byte)
            ):
                return True
            if parent.type == "block":
                if parent not in self.local_items:
                    names = set()
                    for item in parent.named_children:
                        if item.type in {"function_item", "const_item", "static_item", "mod_item"}:
                            names.add(_field(item, "name"))
                        elif item.type == "use_declaration" and (
                            arg := item.child_by_field_name("argument")
                        ):
                            names.update(alias for _, alias in _use_paths(arg))
                    self.local_items[parent] = names
                if not self.local_items[parent].isdisjoint((*spellings, "*")):
                    return True
            child = parent
        return False

    def qualified(self, function: Node) -> tuple[str, ...]:
        function = _rust_expression(function)
        if function.type not in {"identifier", "scoped_identifier"}:
            return ()
        parts = node_text(function).split("::")
        name = parts[0]
        if name in self.functions or self._shadowed(function, name):
            return ()
        return self.imports.get(name, (name,)) + tuple(parts[1:])

    def method(self, function: Node) -> str:
        path = self.qualified(function)
        if path[:-1] == ("axum", "routing") and path[-1] in _VERBS | {"any"}:
            return path[-1]
        return ""

    def bind(self, handler: Node) -> list[str]:
        handler = _rust_expression(handler)
        if handler.type == "closure_expression":
            target = self.targets.get((handler.start_point.row + 1, handler.start_point.column))
            return [target] if target else []
        if handler.type == "identifier" and (value := _let_value(self.scope, handler)):
            if self._shadowed(handler, node_text(handler), since=value):
                return []
            # Resolve one immutable binding at the initializer's source position.
            handler = _rust_expression(value)
        if handler.type == "identifier":
            name = node_text(handler)
            if name not in self.imports and not self._shadowed(handler, name):
                return self.functions.get(name, [])
        return [target for key in self.references(handler) for target in self.files.get(key, [])]

    def actix(self, handler: Node, adapters: set[tuple[Path, str]]) -> list[str]:
        handler = _rust_expression(handler)
        if handler.type != "call_expression":
            return self.bind(handler)
        constructor = handler.child_by_field_name("function")
        args = _named(handler.child_by_field_name("arguments"))
        if (
            constructor
            and len(args) == 1
            and len(adapters.intersection(self.references(constructor))) == 1
        ):
            return self.bind(args[0])
        return []

    def references(self, handler: Node) -> list[tuple[Path, str]]:
        if handler.type not in {"identifier", "scoped_identifier"}:
            return []
        name, *tail = node_text(handler).split("::")
        if self._shadowed(handler, name) or self.module.type != "source_file":
            return []
        if not tail and name not in self.imports:
            return [(self.file, name)]
        # Only follow explicit module paths into inspected files. A terminal
        # function name alone cannot select a handler in another module.
        path = self.imports.get(name, (name,)) + tuple(tail)
        if name not in self.imports and name not in {"crate", "self", "super"} and tail:
            path = self.imports.get("*", ()) + path
        if len(path) < 3 or path[0] not in {"crate", "self", "super"}:
            return []
        directory = _rust_module_directory(self.file)
        if path[0] == "super":
            if _rust_crate_root(self.file):
                return []
            directory = directory.parent
        elif path[0] == "crate" and not _rust_crate_root(self.file):
            # A multi-file Cargo target lives under e.g. src/bin/server/.
            directory = next(
                (
                    p
                    for p in self.file.parents
                    if p.name == "src" or _rust_target_directory(p.parent)
                ),
                self.file.parent,
            )
        if not all(part.isidentifier() for part in path):
            return []
        module = directory
        for part in path[1:-1]:
            module /= part
            if module in self.nonstandard_modules:
                return []
        return [(module.with_suffix(".rs"), path[-1]), (module / "mod.rs", path[-1])]

    def is_axum_router(self, node: Node | None) -> bool:
        """Require each branch that supplies the receiver to trace to an axum router."""
        pending = [node]
        for _ in range(32):
            if not pending:
                return True
            node = pending.pop()
            if node is None:
                break
            node = _rust_expression(node)
            if node.type == "identifier":
                pending.append(_let_value(self.scope, node))
                continue
            if node.type == "if_expression":
                pending.extend(
                    [
                        node.child_by_field_name("consequence"),
                        node.child_by_field_name("alternative"),
                    ]
                )
                continue
            if node.type in {"block", "else_clause"} and (body := _named(node)):
                pending.append(body[-1])
                continue
            if node.type != "call_expression" or not (
                function := node.child_by_field_name("function")
            ):
                break
            if self.qualified(function) == ("axum", "Router", "new"):
                continue
            if _field(function, "field") not in {"route", "merge", "nest", "layer", "with_state"}:
                break
            pending.append(function.child_by_field_name("value"))
        return False


_WARP_CALLBACKS = {"map", "then", "and_then"}


def _warp_filter_head(node: Node | None, scope: ScopeIndex) -> Node | None:
    """Follow direct filter composition, stopping at prior transforms."""
    for _ in range(32):
        if node is None:
            break
        node = _rust_expression(node)
        if node.type == "identifier":
            node = _let_value(scope, node)
            continue
        if node.type == "macro_invocation":
            return node.child_by_field_name("macro")
        if node.type != "call_expression" or not (function := node.child_by_field_name("function")):
            break
        if function.type != "field_expression":
            return function
        if _field(function, "field") not in {"and", "or", "boxed", "unify"}:
            break
        node = function.child_by_field_name("value")
    return None


def _rust_routes(
    root: Node,
    file: Path,
    targets: _RustTargets,
    files: _RustFiles,
    adapters: set[tuple[Path, str]],
    nonstandard_modules: set[Path],
) -> Iterator[_Registration]:
    """Match axum routing chains, actix-web builders and warp filters."""
    modules: dict[Node, _RustModule] = {}
    scope = None
    has_warp = b"warp" in (root.text or b"")
    for call in syntax_nodes(root, frozenset({"call_expression"})):
        function = call.child_by_field_name("function")
        if not function:
            continue
        registration = _field(function, "field")
        if registration in _WARP_CALLBACKS:
            if not has_warp:
                continue
        elif registration not in {"route", "fallback", "to"}:
            continue
        args = _named(call.child_by_field_name("arguments"))
        if len(args) != (2 if registration == "route" else 1):
            continue
        if scope is None:
            scope = ScopeIndex(
                root,
                frozenset({"function_item", "block", "closure_expression", "match_arm"}),
                (
                    ("let_declaration", "pattern"),
                    ("parameter", "pattern"),
                    ("match_arm", "pattern"),
                ),
            )
        module = _rust_module(call)
        if module not in modules:
            modules[module] = _RustModule(module, targets, scope, file, files, nonstandard_modules)
        bindings = modules[module]
        receiver = function.child_by_field_name("value")
        if registration in _WARP_CALLBACKS:
            head = _warp_filter_head(receiver, scope)
            if not head:
                continue
            path = bindings.qualified(head)
            if (path[:-1] == ("warp",) and path[-1] in _VERBS | {"path"}) or (
                path[:-1] == ("warp", "fs") and path[-1] in {"dir", "file"}
            ):
                yield _Registration(
                    call, "warp", registration, args[0], None, bindings.bind(args[0])
                )
            continue
        if registration == "fallback":
            if bindings.is_axum_router(receiver):
                yield _Registration(call, "axum", "FALLBACK", args[0], None, bindings.bind(args[0]))
            continue
        if registration == "to":
            if receiver and (builder := _rust_expression(receiver).child_by_field_name("function")):
                path = bindings.qualified(builder)
                if path[:-1] == ("actix_web", "web") and path[-1] in _VERBS | {"route"}:
                    yield _Registration(
                        call,
                        "actix-web",
                        path[-1].upper(),
                        args[0],
                        None,
                        bindings.actix(args[0], adapters),
                    )
            continue
        current = args[1]
        pending: list[tuple[str, Node]] = []
        while current is not None:
            current = _rust_expression(current)
            if current.type != "call_expression":
                break
            verb = current.child_by_field_name("function")
            handlers = _named(current.child_by_field_name("arguments"))
            if verb is None or len(handlers) != 1:
                break
            if verb.type == "field_expression":
                method = _field(verb, "field")
                if method not in _VERBS:
                    break
                pending.append((method, handlers[0]))
                current = verb.child_by_field_name("value")
                continue
            if method := bindings.method(verb):
                pending.append((method, handlers[0]))
                for method, handler in reversed(pending):
                    yield _Registration(
                        call,
                        "axum",
                        method.upper(),
                        handler,
                        args[0],
                        bindings.bind(handler),
                    )
            break
