"""Identify R, Perl, Julia and PowerShell handlers by their declaration spans."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

from tree_sitter import Node

from trailmark._paths import lower_suffix
from trailmark.analysis._entrypoint_declarations import DeclarationCache
from trailmark.models.annotations import AssetValue, EntrypointKind, EntrypointTag
from trailmark.models.edges import EdgeKind
from trailmark.models.entrypoints import EntrypointEvidence
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind
from trailmark.parsers._binding_index import syntax_nodes
from trailmark.parsers._common import make_location, node_text
from trailmark.parsers._simple import first_child_type
from trailmark.parsers.julia.parser import _definition as julia_definition
from trailmark.parsers.powershell.parser import _literal as powershell_literal

_PLUMBER = re.compile(
    r"^#[*']\s*@(get|post|put|patch|delete|head|options|use|filter|assets|plumber)(\s+\S+)?"
)
_SHINY = {
    "shinyApp": ("ui", "server", "onStart", "options", "uiPattern", "enableBookmarking"),
    "shinyServer": ("func",),
    "runGadget": ("app", "server", "port", "viewer", "stopOnCancel"),
}
_PERL_WEB = {"Mojolicious::Lite", "Dancer", "Dancer2"}
_PERL_METHODS = {"get", "post", "put", "patch", "del", "delete", "options", "any", "websocket"}
_PS_EXPORT = "export-modulemember"
_PS_NAME = re.compile(r"""(['"]?)([\w-]+)\1""")

# Each detector returns the exact handler declaration, the marker and its rule.
type _Handlers = Iterator[tuple[Node, Node, str]]


def _field(node: Node, field: str) -> str:
    value = node.child_by_field_name(field)
    return node_text(value) if value else ""


def _roxygen_markers(item: Node) -> Iterator[Node]:
    """Roxygen imports still require a contiguous comment block."""
    marker = item.prev_named_sibling
    row = item.start_point.row
    while marker and marker.type == "comment" and marker.end_point.row == row - 1:
        previous = marker.prev_named_sibling
        if not previous or previous.end_point.row < row - 1:
            yield marker
        row = marker.start_point.row
        marker = previous


def _plumber_markers(item: Node, source: bytes) -> list[Node]:
    """Plumber scans blank lines and column-zero comments up to the prior expression."""
    markers = []
    end = item.start_byte
    marker = item.prev_named_sibling
    while marker and marker.type == "comment" and not marker.start_point.column:
        # The R grammar omits separators such as semicolons from the syntax tree.
        if not source[marker.end_byte : end].isspace():
            break
        if match := _PLUMBER.match(node_text(marker)):
            if match[1] in {"filter", "assets", "plumber"} or not match[2]:
                # A missing path or a conflicting block kind invalidates the group.
                return []
            markers.append(marker)
        end = marker.start_byte
        marker = marker.prev_named_sibling
    return markers


def _unparenthesized(node: Node) -> Node:
    while node.type == "parenthesized_expression" and (body := node.child_by_field_name("body")):
        node = body
    return node


def _r_value(item: Node) -> tuple[str, Node]:
    """Separate a direct assignment from the expression evaluated on its right or left."""
    item = _unparenthesized(item)
    if item.type == "binary_operator" and (op := _field(item, "operator")) in {"<-", "=", "->"}:
        name = item.child_by_field_name("rhs" if op == "->" else "lhs")
        value = item.child_by_field_name("lhs" if op == "->" else "rhs")
        if name and name.type == "identifier" and value:
            return node_text(name).strip("`"), _unparenthesized(value)
    return "", item


def _r_handlers(root: Node) -> _Handlers:
    # A gadget often declares its own server inside an add-in function. Keep
    # handler bindings local to that body and carry only visible Shiny imports.
    source = root.text or b""
    scopes: list[tuple[Node, set[str], set[str]]] = [(root, set(), set())]
    while scopes:
        block, imports, shadowed = scopes.pop()
        bindings: dict[str, Node] = {}
        for item in block.named_children:
            key, value = _r_value(item)
            if value.type == "call" and (args := value.child_by_field_name("arguments")):
                callee = _field(value, "function")
                arguments = args.children_by_field_name("argument")
                if (
                    callee in {"library", "require"}
                    and callee not in shadowed
                    and arguments
                    and _field(arguments[0], "value") in {"shiny", "'shiny'", '"shiny"'}
                ):
                    imports.update(_SHINY)
                yield from _shiny_handlers(value, imports - shadowed, bindings)
            # A registration on the RHS can still refer to the previous binding.
            if key:
                bindings[key] = value
                if key in _SHINY or key in {"library", "require"}:
                    shadowed.add(key)
            if value.type == "function_definition":
                if block == root:
                    for marker in _plumber_markers(item, source):
                        yield value, marker, "Plumber"
                nested = imports.copy()
                for marker in _roxygen_markers(item):
                    words = node_text(marker).split()
                    if words[:3] == ["#'", "@import", "shiny"]:
                        nested.update(_SHINY)
                    if words[:3] == ["#'", "@importFrom", "shiny"]:
                        nested.update(_SHINY.keys() & words[3:])
                body = value.child_by_field_name("body")
                params = value.child_by_field_name("parameters")
                if body and body.type == "braced_expression" and params:
                    names = {_field(p, "name") for p in params.children_by_field_name("parameter")}
                    scopes.append((body, nested, shadowed | names))


def _shiny_arguments(args: Node, formals: tuple[str, ...]) -> dict[str, Node]:
    """Match exact names, then unique prefixes, then remaining positions as R does."""
    arguments = args.children_by_field_name("argument")
    if len(arguments) != 1 + sum(child.type == "comma" for child in args.named_children):
        return {}  # Omitted arguments can skip positional slots.
    bound: dict[str, Node] = {}
    partial = []
    positional = []
    for arg in arguments:
        value = arg.child_by_field_name("value")
        if not value or value.type == "dots":
            return {}
        value = _unparenthesized(value)
        name = _field(arg, "name")
        if len(name) >= 2 and name[0] == name[-1] and name[0] in "`'\"":
            name = name[1:-1]
        if not name:
            positional.append(value)
        elif name not in formals:
            partial.append((name, value))
        elif name in bound:
            return {}
        else:
            bound[name] = value
    remaining = [name for name in formals if name not in bound]
    for prefix, value in partial:
        matches = [name for name in remaining if name.startswith(prefix)]
        if len(matches) != 1 or matches[0] in bound:
            return {}
        bound[matches[0]] = value
    remaining = [name for name in remaining if name not in bound]
    if len(positional) > len(remaining):
        return {}
    bound.update(zip(remaining, positional, strict=False))
    return bound


def _shiny_handlers(call: Node, imported: set[str], bindings: dict[str, Node]) -> _Handlers:
    """A supplied app keeps its own server even when runGadget also receives server=."""
    for _ in range(2):
        callee = _field(call, "function")
        name = callee.removeprefix("shiny::")
        args = call.child_by_field_name("arguments")
        if not args or name not in _SHINY or (callee == name and name not in imported):
            return
        bound = _shiny_arguments(args, _SHINY[name])
        if name == "shinyApp" and "ui" not in bound:
            return
        if name == "runGadget":
            app = bound.get("app")
            if app is None:
                return
            value = bindings.get(node_text(app).strip("`")) if app.type == "identifier" else app
            if value and value.type == "call":
                constructor = _field(value, "function").split("::")[-1]
                if constructor in {"shinyAppDir", "shinyAppFile", "as.shiny.appobj"}:
                    return  # The app supplies its own server, outside this direct call.
                if constructor == "shinyApp":
                    if value != app:
                        return  # Its assignment already supplied the registration site.
                    call = value
                    continue
        target = bound.get("func" if name == "shinyServer" else "server")
        if target and target.type == "identifier":
            target = bindings.get(node_text(target).strip("`"))
        if target and target.type == "function_definition":
            yield target, call, "Shiny"
        return


def _http_blocks(scope: Node) -> _Handlers:
    """A Julia do block supplies the first positional argument of its call."""
    pending = [scope]
    found = []
    while pending:
        node = pending.pop()
        if node.type in {
            "module_definition",
            "quote_expression",
            "quote_statement",
            "macro_definition",
        }:
            continue
        if (
            node.type == "assignment"
            and node.named_children
            and node_text(node.named_children[0]) == "HTTP"
        ):
            return
        if (definition := julia_definition(node)) and "HTTP" in definition.binding_names:
            continue
        if (
            node.type == "call_expression"
            and node.named_children
            and node_text(node.named_children[0])
            in {
                "HTTP.listen",
                "HTTP.listen!",
                "HTTP.serve",
                "HTTP.serve!",
            }
        ):
            for child in node.named_children:
                if child.type == "do_clause":
                    found.append((child, node, "HTTP.jl"))
        pending.extend(reversed(node.named_children))
    yield from found


def _julia_handlers(root: Node) -> _Handlers:
    """Resolve unique local methods at module-level HTTP.jl server calls."""
    modules = [root]
    while modules:
        functions: dict[str, Node | None] = {}
        imported = False
        for item in modules.pop().named_children:
            if item.type == "module_definition":
                modules.extend(c for c in item.named_children if c.type == "block")
            if item.type in {"using_statement", "import_statement"}:
                imported |= any(
                    c.type == "identifier" and node_text(c) == "HTTP" for c in item.named_children
                )
            if item.type == "const_statement" and item.named_child_count:
                item = item.named_child(0)
            if imported and "HTTP" not in functions:
                yield from _http_blocks(item)
            if definition := julia_definition(item):
                name = definition.name
                functions[name] = item if name not in functions else None
                continue
            if item.type == "assignment" and item.named_child_count >= 2:
                functions[node_text(item.named_child(0))] = None
                item = item.named_children[-1]
            if not imported or "HTTP" in functions or item.type != "call_expression":
                continue
            parts = [c for c in item.named_children if not c.is_extra]
            if len(parts) != 2 or node_text(parts[0]) not in {"HTTP.serve", "HTTP.serve!"}:
                continue
            args = [c for c in parts[1].named_children if not c.is_extra]
            if (
                args
                and args[0].type == "identifier"
                and (target := functions.get(node_text(args[0])))
            ):
                yield target, item, "HTTP.jl"


def _mojo_base(item: Node) -> str:
    if (
        item.type != "use_statement"
        or item.children[0].type != "use"
        or _field(item, "module") != "Mojo::Base"
        or item.named_child_count < 2
    ):
        return ""
    base = item.named_child(1)
    if base.type == "list_expression" and base.named_child_count:
        base = base.named_child(0)
    if base.type not in {"string_literal", "interpolated_string_literal"}:
        return ""
    return _field(base, "content")


def _perl_handlers(root: Node) -> _Handlers:
    framework = ""
    loaded: set[str] = set()
    local = {
        _field(stmt, "name")
        for stmt in root.named_children
        if stmt.type == "subroutine_declaration_statement"
    }
    for item in root.named_children:
        if item.type == "package_statement":
            framework = ""
            loaded.clear()
        if item.type == "use_statement":
            module = _field(item, "module")
            imports = item.children[0].type == "use" and not any(
                c.type == "stub_expression" for c in item.named_children
            )
            if imports:
                loaded.add(module)
            else:
                loaded.discard(module)
            if module in _PERL_WEB:
                framework = module if imports else ""
            if _mojo_base(item) == "Mojolicious":
                framework = "Mojolicious"
            elif imports and not framework and module.startswith("Mojolicious::Plugin::"):
                framework = "Mojolicious helper"
        if not framework:
            continue
        if framework in {"Mojolicious", "Mojolicious helper"}:
            if item.type == "subroutine_declaration_statement" and (
                body := item.child_by_field_name("body")
            ):
                yield from _mojo_handlers(body, application=framework == "Mojolicious")
            continue
        if item.type != "expression_statement" or item.named_child_count != 1:
            continue
        call = item.named_child(0)
        if call.type not in {"ambiguous_function_call_expression", "function_call_expression"}:
            continue
        method = _field(call, "function")
        if method in local or not (handler := _perl_route_argument(call, method)):
            continue
        if (
            framework == "Dancer2"
            and "Dancer2::Plugin::Auth::Extensible" in loaded
            and "require_login" not in local
            and _field(handler, "function") == "require_login"
        ):
            handler = handler.child_by_field_name("arguments")
        if handler and handler.type == "anonymous_subroutine_expression":
            yield handler, call, framework
        elif handler and handler.type == "refgen_expression":
            module = node_text(handler).removeprefix("\\&").rpartition("::")[0]
            if module in loaded:
                yield handler, call, framework


def _perl_route_argument(call: Node, method: str) -> Node | None:
    args = call.child_by_field_name("arguments")
    if method not in _PERL_METHODS or not args or args.type != "list_expression":
        return None
    parts = [c for c in args.named_children if not c.is_extra]
    if parts and parts[0].type == "anonymous_array_expression" and method == "any":
        parts = parts[1:]
    if len(parts) >= 2 and parts[0].type in {"string_literal", "interpolated_string_literal"}:
        return parts[1]
    return None


def _mojo_router(node: Node | None) -> bool:
    if node and node.type == "method_call_expression" and _field(node, "method") == "namespaces":
        node = node.child_by_field_name("invocant")
    return bool(
        node
        and node.type == "method_call_expression"
        and _field(node, "invocant") == "$self"
        and _field(node, "method") == "routes"
    )


def _mojo_scope(value: Node | None, routers: dict[str, bool]) -> bool | None:
    """Return whether a known router uses the default controller namespace."""
    if not value:
        return None
    if _mojo_router(value):
        return _field(value, "method") == "routes"
    if value.type == "scalar":
        return routers.get(node_text(value))
    if _field(value, "method") == "to":
        value = value.child_by_field_name("invocant")
    if value and _field(value, "method") == "under":
        return routers.get(_field(value, "invocant"))
    return None


def _mojo_handlers(body: Node, *, application: bool) -> _Handlers:
    """Follow a direct $self->routes call or a lexical router in this subroutine."""
    routers: dict[str, bool] = {}
    for statement in body.named_children:
        if statement.type != "expression_statement" or statement.named_child_count != 1:
            # A branch may replace a router with a subroute in the same scope.
            if routers:
                for write in syntax_nodes(statement, frozenset({"assignment_expression"})):
                    name = _field(write, "left")
                    value = write.child_by_field_name("right")
                    if name in routers and _mojo_scope(value, routers) != routers[name]:
                        del routers[name]
            continue
        call = statement.named_child(0)
        if call.type == "assignment_expression" and (left := call.child_by_field_name("left")):
            variable = left.child_by_field_name("variable") or left
            routers.pop(node_text(variable), None)
            scope = _mojo_scope(call.child_by_field_name("right"), routers)
            if (
                left.type == "variable_declaration"
                and variable.type == "scalar"
                and scope is not None
            ):
                routers[node_text(variable)] = scope
        if call.type != "method_call_expression":
            continue
        if _field(call, "method") == "namespaces" and _field(call, "invocant") in routers:
            routers[_field(call, "invocant")] = False
        controller = _field(call, "method") == "to"
        route = call.child_by_field_name("invocant") if controller else call
        if not route or route.type != "method_call_expression":
            continue
        receiver = route.child_by_field_name("invocant")
        if not receiver or (node_text(receiver) not in routers and not _mojo_router(receiver)):
            continue
        if controller:
            # Explicit controller namespaces override the conventional App::Controller.
            if not routers.get(node_text(receiver), _field(receiver, "method") == "routes"):
                continue
            target = call.child_by_field_name("arguments")
            path = route.child_by_field_name("arguments")
            if (
                _field(route, "method") in _PERL_METHODS
                and path
                and path.type in {"string_literal", "interpolated_string_literal"}
                and target
                and target.type in {"string_literal", "interpolated_string_literal"}
                and target.named_child_count == 1
                and re.fullmatch(r"[a-z]\w*#[a-z]\w*", _field(target, "content"))
            ):
                yield target, call, "Mojolicious"
            continue
        handler = _perl_route_argument(route, _field(route, "method"))
        if application and handler and handler.type == "anonymous_subroutine_expression":
            yield handler, call, "Mojolicious"


class _PerlImports:
    """Resolve qualified code references through the parser's package import edges."""

    def __init__(self, graph: CodeGraph, declarations: DeclarationCache) -> None:
        self.packages: dict[tuple[str, str], str | None] = {}
        self.functions: dict[tuple[str, str], str | None] = {}
        self.controllers: dict[Path, str] = {}
        self.routers: dict[str, list[Path]] = {}
        for unit in graph.nodes.values():
            path = unit.location.file_path
            if unit.kind != NodeKind.NAMESPACE or lower_suffix(path) != ".pm":
                continue
            parts = unit.name.split("::")
            file = Path(path).with_suffix("")
            if file.parts[-len(parts) :] != tuple(parts):
                continue
            root = declarations.syntax_root(path)
            if not root or sum(c.type == "package_statement" for c in root.named_children) != 1:
                continue
            if (
                len(parts) > 2
                and parts[-2] == "Controller"
                and any(
                    _mojo_base(item) == "Mojolicious::Controller" for item in root.named_children
                )
            ):
                self.controllers[file] = unit.id
            elif any(_mojo_base(item) == "Mojolicious" for item in root.named_children):
                self.routers[path] = [file]
            else:
                # A routing helper may sit below the application's package.
                self.routers[path] = [file, *file.parents[: len(parts) - 1]]
        for edge in graph.edges:
            if edge.kind not in {EdgeKind.IMPORTS, EdgeKind.CONTAINS}:
                continue
            source = graph.nodes.get(edge.source_id)
            target = graph.nodes.get(edge.target_id)
            if (
                not source
                or not target
                or lower_suffix(source.location.file_path) not in {".pl", ".pm"}
            ):
                continue
            if edge.kind == EdgeKind.IMPORTS and target.kind == NodeKind.NAMESPACE:
                key = source.location.file_path, target.name
                self.packages[key] = target.id if key not in self.packages else None
            elif (
                edge.kind == EdgeKind.CONTAINS
                and source.kind == NodeKind.NAMESPACE
                and target.kind == NodeKind.FUNCTION
            ):
                key = source.id, target.name
                self.functions[key] = target.id if key not in self.functions else None

    def resolve(self, path: str, reference: str) -> str | None:
        package, _, name = reference.removeprefix("\\&").rpartition("::")
        owner = self.packages.get((path, package))
        return self.functions.get((owner, name)) if owner else None

    def controller(self, path: str, action: str) -> str | None:
        """Require a unique conventional controller in the same package tree."""
        controller, _, method = action.partition("#")
        name = "".join(part.capitalize() for part in controller.split("_"))
        candidates = [
            owner
            for directory in self.routers.get(path, ())
            if (owner := self.controllers.get(directory / "Controller" / name))
        ]
        return self.functions.get((candidates[0], method)) if len(candidates) == 1 else None


def _powershell_name(item: Node) -> tuple[str, str]:
    name = first_child_type(item, {"function_name"})
    raw = node_text(name) if name else ""
    scope, _, member = raw.rpartition(":")
    return scope.casefold(), member


def _powershell_command(item: Node) -> Node | None:
    if item.type != "pipeline" or item.named_child_count != 1 or item.has_error:
        return None
    chain = item.named_child(0)
    if chain.type != "pipeline_chain" or chain.named_child_count != 1:
        return None
    command = chain.named_child(0)
    return command if command.type == "command" else None


def _powershell_export_names(command: Node) -> Iterator[str]:
    elements = command.child_by_field_name("command_elements")
    exports = False
    for part in elements.named_children if elements else []:
        if part.type == "command_parameter":
            exports = node_text(part).casefold() == "-function"
        elif exports and part.type in {"generic_token", "array_literal_expression"}:
            names = node_text(part)
            if names.startswith("@(") and names.endswith(")"):
                names = names[2:-1]
            literals = [_PS_NAME.fullmatch(name.strip()) for name in names.split(",")]
            if all(literals):
                yield from (literal[2].casefold() for literal in literals if literal)


def _powershell_destination(command: Node, parameter: str) -> str:
    """Read a literal first positional argument or the named destination."""
    elements = command.child_by_field_name("command_elements")
    parts = (
        [part for part in elements.named_children if part.type != "command_argument_sep"]
        if elements
        else []
    )
    if not parts:
        return ""
    for index, part in enumerate(parts[:-1]):
        if part.type == "command_parameter" and node_text(part).casefold() == parameter:
            return (powershell_literal(parts[index + 1]) or "").casefold()
    return (powershell_literal(parts[0]) or "").casefold()


class _PowerShellExports:
    """Keep the command table separate from names already selected for export."""

    def __init__(self) -> None:
        self.functions: dict[str, Node] = {}
        self.selected: dict[str, Node] = {}
        self.sites: list[tuple[str, Node]] = []
        self.uncertain: set[str] = set()
        self.implicit = True
        self.shadow: Node | None = None
        self.alias = False

    def declare(self, item: Node) -> None:
        scope, name = _powershell_name(item)
        key = name.casefold()
        kind = item.children[0].type
        if kind not in {"function", "filter"} or not re.fullmatch(r"[\w-]+", name):
            return
        if scope not in {"", "private", "local", "script", "global"}:
            return
        if key == _PS_EXPORT:
            self.shadow = item
        if scope == "global":
            return
        # Redefining a function updates an already exported command. Switching
        # between function and filter creates a separate command instead.
        prior = self.functions.get(key)
        if prior and self.selected.get(key) == prior and prior.children[0].type == kind:
            self.selected[key] = item
        self.functions[key] = item

    def command(self, command: Node) -> None:
        name = _field(command, "command_name").casefold()
        if name == _PS_EXPORT and self.shadow:
            # An empty function hides the cmdlet without setting exports.
            if (
                first_child_type(self.shadow, {"script_block"})
                or len(syntax_nodes(command, frozenset({"command"}))) > 1
            ):
                self.implicit = False
            return
        # An actual export command disables defaults, even an empty one.
        # Other executable setup can change aliases, definitions or exports.
        self.implicit = False
        builtin = name.rsplit("\\", 1)[-1]
        if builtin in {"set-alias", "new-alias", "sal", "nal"}:
            self.alias |= _powershell_destination(command, "-name") in {"", _PS_EXPORT}
            return
        if builtin in {"remove-item", "ri", "rm", "set-item", "si"}:
            path = _powershell_destination(command, "-path")
            if path.startswith("function:"):
                key = path.removeprefix("function:").lstrip("\\/")
                self.functions.pop(key, None)
                if builtin in {"set-item", "si"}:
                    self.uncertain.add(key)
            return
        if name == _PS_EXPORT and (self.alias or _PS_EXPORT in self.uncertain):
            return
        if name not in {_PS_EXPORT, r"microsoft.powershell.core\export-modulemember"}:
            return
        for key in _powershell_export_names(command):
            target = self.functions.get(key)
            if target and self.selected.setdefault(key, target) == target:
                self.sites.append((key, command))


def _powershell_handlers(root: Node) -> _Handlers:
    exports = _PowerShellExports()
    for statements in root.named_children:
        if statements.type != "statement_list":
            if statements.type != "comment" and syntax_nodes(statements, frozenset({"command"})):
                exports.implicit = False
            continue
        for item in statements.named_children:
            if item.type in {"comment", "empty_statement", "class_statement", "enum_statement"}:
                continue
            if item.type == "function_statement":
                exports.declare(item)
            elif command := _powershell_command(item):
                exports.command(command)
            else:
                exports.implicit = False
                for nested in syntax_nodes(item, frozenset({"function_statement"})):
                    exports.uncertain.add(_powershell_name(nested)[1].casefold())
    for key, site in exports.sites:
        if key not in exports.uncertain:
            yield exports.selected[key], site, "PowerShell"
    if exports.implicit and not root.has_error:
        for target in exports.functions.values():
            yield target, target, "PowerShell"


def _powershell_default(graph: CodeGraph, target: str, module: str, path: str, site: Node) -> None:
    graph.add_entrypoint_evidence(
        EntrypointEvidence(
            target,
            "declaration",
            "powershell.implicit_export",
            make_location(site, path),
            source_id=module,
            symbol=_powershell_name(site)[1],
            unresolved=("manifest_exports", "import_selection", "runtime_activation"),
        )
    )


_HANDLERS = {
    ".r": _r_handlers,
    ".jl": _julia_handlers,
    ".pl": _perl_handlers,
    ".pm": _perl_handlers,
    ".ps1": _powershell_handlers,
    ".psm1": _powershell_handlers,
}


def detect_script_handlers(
    graph: CodeGraph, declarations: DeclarationCache
) -> dict[str, EntrypointTag]:
    """Bind direct source markers to functions from inspected files only."""
    files: dict[str, dict[tuple[int, int | None], str]] = {}
    modules: dict[str, str] = {}
    for unit in graph.nodes.values():
        if unit.kind == NodeKind.MODULE and lower_suffix(unit.location.file_path) == ".psm1":
            modules[unit.location.file_path] = unit.id
        if unit.kind == NodeKind.MODULE and lower_suffix(unit.location.file_path) in {".pl", ".pm"}:
            # A router module may contain only imported code references.
            files.setdefault(unit.location.file_path, {})
        if unit.kind != NodeKind.FUNCTION or unit.name == "<script>":
            continue
        location = unit.location
        if unit.name == "main" and (marker := graph._parse_state.julia_main_markers.get(location)):
            graph.add_entrypoint_evidence(
                EntrypointEvidence(
                    unit.id,
                    "language",
                    "julia.main",
                    marker,
                    symbol="@main",
                    unresolved=(
                        "runtime_activation",
                        "launcher_version",
                        "main_binding",
                        "method_dispatch",
                    ),
                )
            )
        if lower_suffix(location.file_path) in _HANDLERS:
            files.setdefault(location.file_path, {})[location.start_line, location.start_col] = (
                unit.id
            )
    result = {}
    perl = None
    for path, functions in files.items():
        root = declarations.syntax_root(path)
        if root is None:
            continue
        for handler, site, framework in _HANDLERS[lower_suffix(path)](root):
            if handler.type in {
                "refgen_expression",
                "string_literal",
                "interpolated_string_literal",
            }:
                if perl is None:
                    perl = _PerlImports(graph, declarations)
                if handler.type == "refgen_expression":
                    target = perl.resolve(path, node_text(handler))
                else:
                    target = perl.controller(path, _field(handler, "content"))
            else:
                target = functions.get((handler.start_point.row + 1, handler.start_point.column))
            if target:
                export = framework == "PowerShell"
                if export and site.type == "function_statement":
                    if path in modules:
                        _powershell_default(graph, target, modules[path], path, site)
                    continue
                result[target] = EntrypointTag(
                    EntrypointKind.API,
                    description="PowerShell module export"
                    if export
                    else f"{framework} HTTP handler",
                    asset_value=AssetValue.MEDIUM if export else AssetValue.HIGH,
                )
                graph.add_entrypoint_evidence(
                    EntrypointEvidence(
                        target,
                        "heuristic",
                        "powershell.export" if export else "script.handler",
                        make_location(site, path),
                        details=(("framework", framework),),
                        unresolved=("runtime_activation",),
                    )
                )
    return result
