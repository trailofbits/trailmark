"""Bind ASP.NET Core Minimal APIs and conventional MVC actions to C# callables."""

from __future__ import annotations

from collections.abc import Iterator

from tree_sitter import Node

from trailmark._paths import lower_suffix
from trailmark.analysis._entrypoint_declarations import DeclarationCache
from trailmark.analysis._framework_attributes import api_tag, dotnet_handler
from trailmark.models.annotations import EntrypointTag
from trailmark.models.entrypoints import EntrypointEvidence
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind
from trailmark.parsers._binding_index import ScopeIndex, syntax_nodes
from trailmark.parsers._common import make_location, node_text

_METHODS = {"MapGet", "MapPost", "MapPut", "MapDelete", "MapPatch", "MapMethods"}
_TYPES = {
    "WebApplication": "Builder",
    "WebApplicationBuilder": "Builder",
    "IEndpointRouteBuilder": "Routing",
    "RouteGroupBuilder": "Routing",
}
_SCOPES = frozenset(
    {
        "compilation_unit",
        "declaration_list",
        "block",
        "method_declaration",
        "constructor_declaration",
        "local_function_statement",
        "lambda_expression",
        "anonymous_method_expression",
        "foreach_statement",
        "catch_clause",
        "for_statement",
    }
)
_FIELDS = tuple(
    (kind, "name")
    for kind in (
        "variable_declarator",
        "method_declaration",
        "local_function_statement",
        "class_declaration",
        "struct_declaration",
        "interface_declaration",
        "using_directive",
        "property_declaration",
        "catch_declaration",
    )
) + (("foreach_statement", "left"),)


def _member(call: Node) -> tuple[Node, str] | None:
    function = call.child_by_field_name("function")
    if function is None or function.type != "member_access_expression":
        return None
    owner = function.child_by_field_name("expression")
    name = function.child_by_field_name("name")
    return (owner, node_text(name)) if owner and name else None


def _children(node: Node | None) -> list[Node]:
    return [c for c in node.named_children if not c.is_extra] if node else []


def _initializer(decl: Node, use: Node) -> Node | None:
    if decl.type != "variable_declarator" or decl.end_byte > use.start_byte:
        return None
    statement = decl.parent.parent if decl.parent else None
    if not statement or statement.type != "local_declaration_statement":
        return None
    children = _children(decl)
    return children[1] if len(children) == 2 else None


def _imports(root: Node, namespace: str) -> bool:
    return any(
        node.type == "using_directive"
        and node.child_by_field_name("name") is None
        and not any(c.type == "static" for c in node.children)
        and any(c.text == namespace.encode() for c in _children(node))
        for node in root.named_children
    )


def _mvc_public(node: Node, excluded: str) -> bool:
    modifiers = {node_text(c) for c in node.named_children if c.type == "modifier"}
    if "public" not in modifiers or modifiers & {"abstract", "static"}:
        return False
    for child in node.named_children:
        if child.type == "type_parameter_list":
            return False
        if child.type == "attribute_list":
            for attribute in child.named_children:
                name = attribute.child_by_field_name("name")
                if (
                    name
                    and node_text(name).rsplit(".", 1)[-1].removesuffix("Attribute") == excluded
                ):
                    return False
    return True


class _Routes:
    def __init__(self, root: Node) -> None:
        self.scope = ScopeIndex(root, _SCOPES, _FIELDS)
        self.builder_import = _imports(root, "Microsoft.AspNetCore.Builder")
        self.written: set[int] = set()
        self.methods: dict[tuple[int, str], list[Node]] = {}
        for node in syntax_nodes(root, frozenset({"method_declaration", "assignment_expression"})):
            if node.type == "method_declaration":
                name = node.child_by_field_name("name")
                if name and node.parent:
                    self.methods.setdefault((node.parent.id, node_text(name)), []).append(node)
            elif (
                (left := node.child_by_field_name("left"))
                and left.type == "identifier"
                and (decl := self.binding(left))
            ):
                self.written.add(decl.id)

    def binding(self, node: Node) -> Node | None:
        name = node_text(node)
        declaration = self.scope.declaration(node, name, ordered=False)
        # A single untyped lambda parameter has no parameter_list in this grammar.
        parent = node.parent
        while parent is not None:
            if parent.type == "lambda_expression":
                parameter = parent.child_by_field_name("parameters")
                if (
                    parameter
                    and parameter.type == "implicit_parameter"
                    and node_text(parameter) == name
                ):
                    return parameter
            if parent.type == "declaration_list":
                # A class cannot capture locals from the top-level program.
                if (
                    declaration
                    and declaration.type in {"variable_declarator", "local_function_statement"}
                    and not parent.start_byte <= declaration.start_byte < parent.end_byte
                ):
                    return None
                break
            parent = parent.parent
        return declaration

    def receiver(self, node: Node, depth: int = 0) -> str:
        """Follow a bounded chain of local initializers and known builder calls."""
        if depth >= 16:
            return ""
        if node.type == "identifier":
            decl = self.binding(node)
            if decl is None:
                return ""
            # A field's declared type survives assignments such as Build()
            # during setup and null during shutdown.
            variable = decl.parent
            if (
                decl.type == "variable_declarator"
                and variable
                and variable.parent
                and variable.parent.type == "field_declaration"
                and (typ := variable.child_by_field_name("type"))
                and (self.builder_import or typ.type == "qualified_name")
                and self.framework_type(typ) == "WebApplication"
            ):
                return "app"
            if decl.id in self.written:
                return ""
            if decl.type == "parameter":
                typ = decl.child_by_field_name("type")
                if typ and (name := self.framework_type(typ)):
                    return "builder" if name == "WebApplicationBuilder" else "app"
            if value := _initializer(decl, node):
                return self.receiver(value, depth + 1)
            return ""
        member = _member(node)
        if member is None:
            return ""
        owner, method = member
        if method in {"Create", "CreateBuilder", "CreateSlimBuilder"} and (
            self.framework_type(owner) == "WebApplication"
        ):
            return "app" if method == "Create" else "builder"
        if method in {"Build", "MapGroup"}:
            expected = "builder" if method == "Build" else "app"
            if self.receiver(owner, depth + 1) == expected:
                return "app"
        return ""

    def framework_type(self, node: Node) -> str:
        text = node_text(node).removeprefix("global::")
        name = text.rsplit(".", 1)[-1]
        if name in _TYPES and (
            text == f"Microsoft.AspNetCore.{_TYPES[name]}.{name}"
            or text == name
            and self.binding(node) is None
        ):
            return name
        return ""

    def handlers(self, node: Node) -> list[Node]:
        inline = {"lambda_expression", "anonymous_method_expression"}
        if node.type in inline:
            return [node]
        if node.type == "identifier":
            decl = self.binding(node)
            if decl is None or decl.id in self.written:
                return []
            if decl.type == "local_function_statement":
                return [decl]
            if (value := _initializer(decl, node)) and value.type in inline:
                return [value]
            if decl.type != "method_declaration" or decl.parent is None:
                return []
            methods = self.methods.get((decl.parent.id, node_text(node)), [])
        elif node.type == "member_access_expression":
            owner = node.child_by_field_name("expression")
            name = node.child_by_field_name("name")
            if owner is None or name is None or owner.type != "identifier":
                return []
            typ = self.binding(owner)
            if not typ or typ.type not in {"class_declaration", "struct_declaration"}:
                return []
            body = typ.child_by_field_name("body")
            methods = self.methods.get((body.id, node_text(name)), []) if body else []
            methods = [
                m
                for m in methods
                if any(c.type == "modifier" and node_text(c) == "static" for c in m.children)
            ]
        else:
            return []
        # Delegate overload resolution requires compiler type information.
        return methods if all(m.child_by_field_name("body") for m in methods) else []


def _mvc_actions(root: Node, routes: _Routes) -> Iterator[Node]:
    """Recognize conventional actions without inferring a concrete route."""
    for owner in syntax_nodes(root, frozenset({"class_declaration"})):
        parent = owner.parent
        if parent and parent.type == "declaration_list":
            parent = parent.parent
        name = owner.child_by_field_name("name")
        if (
            not parent
            or parent.type not in {"compilation_unit", "namespace_declaration"}
            or not name
            or not node_text(name).endswith("Controller")
            or not _mvc_public(owner, "NonController")
        ):
            continue
        bases = next((_children(c) for c in owner.named_children if c.type == "base_list"), [])
        if not bases or bases[0].type != "identifier" or routes.binding(bases[0]):
            continue
        base = node_text(bases[0])
        if base != "ControllerBase" and (
            not base.endswith("Controller") or base.startswith("I") and base[1:2].isupper()
        ):
            continue
        for method in _children(owner.child_by_field_name("body")):
            if method.type != "method_declaration" or not method.child_by_field_name("body"):
                continue
            result = method.child_by_field_name("returns")
            if (
                result
                and result.text == b"IActionResult"
                and not routes.binding(result)
                and _mvc_public(method, "NonAction")
            ):
                yield method


def detect_minimal_api(
    graph: CodeGraph, declarations: DeclarationCache
) -> dict[str, EntrypointTag]:
    """Tag only bound route handlers and retain evidence for unresolved method groups."""
    files: dict[str, dict[tuple[int, int | None], str]] = {}
    for unit in graph.nodes.values():
        loc = unit.location
        if lower_suffix(loc.file_path) == ".cs":
            units = files.setdefault(loc.file_path, {})
            if unit.kind in {NodeKind.FUNCTION, NodeKind.METHOD}:
                units[loc.start_line, loc.start_col] = unit.id
    result: dict[str, EntrypointTag] = {}
    for path, units in files.items():
        root = declarations.syntax_root(path)
        if root is None:
            continue
        source = root.text or b""
        mvc = b"IActionResult" in source and _imports(root, "Microsoft.AspNetCore.Mvc")
        if not mvc and b"Map" not in source:
            continue
        routes = _Routes(root)
        if mvc:
            for action in _mvc_actions(root, routes):
                row, col = action.start_point
                key = units.get((row + 1, col))
                if key and not dotnet_handler(declarations, graph.nodes[key], vb=False):
                    result[key] = api_tag("ASP.NET Core MVC action (convention)")
        if b"Map" not in source:
            continue
        for call in syntax_nodes(root, frozenset({"invocation_expression"})):
            member = _member(call)
            if member is None or member[1] not in _METHODS or routes.receiver(member[0]) != "app":
                continue
            method = member[1]
            args = _children(call.child_by_field_name("arguments"))
            if len(args) != (3 if method == "MapMethods" else 2):
                continue
            last = _children(args[-1])
            if not last or any(a.child_by_field_name("name") for a in args):
                continue
            handler = last[-1]
            targets = [
                units.get((target.start_point.row + 1, target.start_point.column))
                for target in routes.handlers(handler)
            ]
            for key in targets or [None]:
                resolved = len(targets) == 1 and key is not None
                graph.add_entrypoint_evidence(
                    EntrypointEvidence(
                        key,
                        "heuristic",
                        "aspnet.route",
                        make_location(call, path),
                        symbol=node_text(handler)[:120],
                        binding="resolved" if resolved else "ambiguous" if key else "unresolved",
                        details=(("framework", "aspnet"), ("method", method)),
                        arguments=tuple(node_text(arg)[:120] for arg in args[:-1]),
                        unresolved=(() if resolved else ("handler_binding",))
                        + ("registrar_semantics", "runtime_activation"),
                    )
                )
                if resolved and key:
                    result[key] = api_tag("ASP.NET Core Minimal API handler")
    return result
