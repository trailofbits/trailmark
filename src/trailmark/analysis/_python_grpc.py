"""Match Python gRPC methods to a generated servicer's own registration table."""

import re

from tree_sitter import Node

from trailmark.analysis._entrypoint_declarations import DeclarationCache
from trailmark.analysis._python_decorators import _arguments, _string_value, expression_bindings
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, NodeKind
from trailmark.parsers._binding_index import syntax_nodes
from trailmark.parsers._common import node_text

_RPC_HANDLERS = {
    "grpc.unary_unary_rpc_method_handler",
    "grpc.unary_stream_rpc_method_handler",
    "grpc.stream_unary_rpc_method_handler",
    "grpc.stream_stream_rpc_method_handler",
}


def _named(node: Node) -> list[Node]:
    return [child for child in node.named_children if not child.is_extra]


def _assigned(node: Node, name: str) -> Node | None:
    left = node.child_by_field_name("left")
    if node.type == "assignment" and left is not None and node_text(left) == name:
        return node.child_by_field_name("right")
    return None


def _registration(node: Node, service: str, imports: dict[Node, str]) -> set[str] | None:
    """Verify the generated dictionary reaches this service's generic handler."""
    parameters = node.child_by_field_name("parameters")
    body = node.child_by_field_name("body")
    if node.has_error or parameters is None or body is None:
        return None
    if [arg.text for arg in _named(parameters)] != [b"servicer", b"server"]:
        return None
    steps = _named(body)
    if len(steps) not in {3, 4}:
        return None
    table = _assigned(steps[0], "rpc_method_handlers")
    factory = _assigned(steps[1], "generic_handler")
    if table is None or table.type != "dictionary" or factory is None:
        return None
    function = factory.child_by_field_name("function")
    if not function or imports.get(function) != "grpc.method_handlers_generic_handler":
        return None
    args = _arguments(factory)
    if len(args) != 2 or args[0].type != "string" or args[1].text != b"rpc_method_handlers":
        return None
    target = _string_value(args[0])
    if not target or target.rsplit(".", 1)[-1] != service:
        return None
    install = steps[2].child_by_field_name("function")
    values = _arguments(steps[2])
    if (
        not install
        or install.text != b"server.add_generic_rpc_handlers"
        or len(values) != 1
        or values[0].type != "tuple"
        or [n.text for n in _named(values[0])] != [b"generic_handler"]
    ):
        return None
    if len(steps) == 4:
        register = steps[3].child_by_field_name("function")
        if not register or register.text != b"server.add_registered_method_handlers":
            return None
        if [n.text for n in _arguments(steps[3])] != [n.text for n in args]:
            return None

    methods: set[str] = set()
    for pair in _named(table):
        key = pair.child_by_field_name("key")
        handler = pair.child_by_field_name("value")
        if not key or key.type != "string" or not handler or handler.type != "call":
            return None
        name = _string_value(key)
        if not name or name in methods:
            return None
        callee = handler.child_by_field_name("function")
        arguments = _arguments(handler)
        if not callee or imports.get(callee) not in _RPC_HANDLERS:
            return None
        if not arguments or node_text(arguments[0]) != f"servicer.{name}":
            return None
        methods.add(name)
    return methods


def grpc_services(graph: CodeGraph, declarations: DeclarationCache) -> dict[str, set[str]]:
    """Index only selected generated modules by exact class identity."""
    result = {}
    for module in graph.nodes.values():
        if module.kind != NodeKind.MODULE or not module.id.endswith("_pb2_grpc"):
            continue
        path = module.location.file_path
        root = declarations.syntax_root(path)
        if root is None or root.type != "module":
            continue
        callees = [
            fn
            for call in syntax_nodes(root, frozenset({"call"}))
            if (fn := call.child_by_field_name("function")) is not None
        ]
        imports = {
            fn: binding.path
            for fn, binding in expression_bindings(root, path, callees).items()
            if binding.binding == "import_module" and binding.path
        }
        seen: set[str] = set()
        for node in root.named_children:
            name = node.child_by_field_name("name")
            if node.type != "function_definition" or not name:
                continue
            match = re.fullmatch(r"add_(\w+)Servicer_to_server", node_text(name))
            if not match:
                continue
            owner = f"{module.id}:{match[1]}Servicer"
            if owner in seen:
                result.pop(owner, None)
                continue
            seen.add(owner)
            base = graph.nodes.get(owner)
            if base is None or base.kind != NodeKind.CLASS:
                continue
            methods = _registration(node, match[1], imports)
            if methods is not None and all(
                (member := graph.nodes.get(f"{owner}.{method}")) and member.kind == NodeKind.METHOD
                for method in methods
            ):
                result[owner] = methods
    return result


def is_grpc_method(
    unit: CodeUnit, base: str, services: dict[str, set[str]], declarations: DeclarationCache
) -> bool:
    """Use the generated RPC list when available and retain the snippet heuristic."""
    if not base.endswith("Servicer"):
        return False
    if base not in services:
        return (
            re.search(r"_pb2_grpc[.:]\w+Servicer$", base) is not None
            and unit.name[:1].isupper()
            and len(unit.parameters) == 2
            and unit.parameters[-1].name in {"context", "_context", "unused_context", "ctx"}
        )
    if unit.name not in services[base]:
        return False

    # gRPC passes the request (or iterator) and context positionally after binding.
    method = declarations.declaration(unit)
    params = method.child_by_field_name("parameters") if method else None
    if params is None or params.has_error:
        return False
    decorators = declarations.decorators(unit)
    if "@property" in decorators:
        return False
    count = 2 if "@staticmethod" in decorators else 3
    args = [arg for arg in _named(params) if arg.type != "positional_separator"]
    return len(args) == count and all(
        arg.type in {"identifier", "default_parameter", "typed_default_parameter"}
        or (arg.type == "typed_parameter" and arg.named_children[0].type == "identifier")
        for arg in args
    )
