"""Match declaration-owned JVM and .NET framework attributes."""

from __future__ import annotations

from tree_sitter import Node

from trailmark.analysis._entrypoint_declarations import (
    DeclarationCache,
    _attribute_texts,
    _owned_attributes,
)
from trailmark.models.annotations import AssetValue, EntrypointKind, EntrypointTag, TrustLevel
from trailmark.models.entrypoints import EntrypointEvidence
from trailmark.models.nodes import CodeUnit, NodeKind
from trailmark.parsers._common import make_location, node_text
from trailmark.parsers._simple import child_text, first_child_type

_SPRING_HTTP = {
    "GetMapping",
    "PostMapping",
    "PutMapping",
    "DeleteMapping",
    "PatchMapping",
    "RequestMapping",
}
_JAX_RS = {"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"}
_GRAPHQL = {"QueryMapping", "MutationMapping", "SubscriptionMapping"}
_LISTENERS = {
    "KafkaListener": ("org.springframework.kafka.annotation", "Kafka listener"),
    "RabbitListener": ("org.springframework.amqp.rabbit.annotation", "RabbitMQ listener"),
    "JmsListener": ("org.springframework.jms.annotation", "JMS listener"),
    "SqsListener": ("io.awspring.cloud.sqs.annotation", "SQS listener"),
}
_ANDROID_METHODS = {
    "onCreate",
    "onStart",
    "onResume",
    "onNewIntent",
    "onActivityResult",
    "onReceive",
    "onBind",
    "onHandleIntent",
    "onStartCommand",
}
_ANDROID_BASES = {
    "Activity",
    "ComponentActivity",
    "AppCompatActivity",
    "FragmentActivity",
    "Service",
    "IntentService",
    "JobService",
    "BroadcastReceiver",
    "Application",
    "ContentProvider",
}
_HTTP = {
    "HttpGet",
    "HttpPost",
    "HttpPut",
    "HttpDelete",
    "HttpPatch",
    "HttpHead",
    "HttpOptions",
    "Route",
    "AcceptVerbs",
}
_MVC = {"Microsoft.AspNetCore.Mvc", "System.Web.Http", "System.Web.Mvc"}
_AZURE = {"Microsoft.Azure.WebJobs", "Microsoft.Azure.Functions.Worker"}


def api_tag(description: str) -> EntrypointTag:
    """Tag a declaration that implements an external API."""
    return EntrypointTag(
        EntrypointKind.API, TrustLevel.UNTRUSTED_EXTERNAL, description, AssetValue.HIGH
    )


def jvm_handler(cache: DeclarationCache, unit: CodeUnit, *, kotlin: bool) -> EntrypointTag | None:
    """Use explicit imports when present, including aliases and conflicting names."""
    for annotation in cache.jvm_annotations(unit):
        package, _, name = annotation.rpartition(".")
        if name in _SPRING_HTTP and package in {"", "org.springframework.web.bind.annotation"}:
            return api_tag("Spring MVC/WebFlux handler" + (" (Kotlin)" if kotlin else ""))
        if name in _JAX_RS and package in {"", "javax.ws.rs", "jakarta.ws.rs"}:
            # Retrofit uses the same annotations on client interfaces.
            if not package and "retrofit2.http" in cache.wildcard_imports(unit.location.file_path):
                continue
            return api_tag("JAX-RS handler")
        if name in _GRAPHQL and package in {
            "",
            "org.springframework.graphql.data.method.annotation",
        }:
            return api_tag("Spring GraphQL handler")
        if name == "RabbitHandler" and _rabbit_listener_class(cache, unit):
            name = "RabbitListener"
        if name in _LISTENERS:
            prefix, description = _LISTENERS[name]
            if (
                not package
                or package == prefix
                or (
                    name == "SqsListener"
                    and package == "io.awspring.cloud.messaging.listener.annotation"
                )
            ):
                return EntrypointTag(
                    EntrypointKind.THIRD_PARTY,
                    TrustLevel.SEMI_TRUSTED_EXTERNAL,
                    description,
                    AssetValue.MEDIUM,
                )
    if (
        unit.name in _ANDROID_METHODS
        and unit.kind == NodeKind.METHOD
        and _android_component(cache, unit)
    ):
        return api_tag("Android component lifecycle method")
    return None


def _rabbit_listener_class(cache: DeclarationCache, unit: CodeUnit) -> bool:
    """A RabbitHandler method needs a RabbitListener on its own declaring class."""
    method = cache.declaration(unit)
    if not method or not method.parent or method.parent.type != "class_body":
        return False
    owner = method.parent.parent
    if not owner or owner.type != "class_declaration":
        return False
    imports = cache.jvm_imports(unit.location.file_path)
    package, _ = _LISTENERS["RabbitListener"]
    for marker in _owned_attributes(owner):
        local = marker.removeprefix("@").partition("(")[0].strip()
        if imports.get(local, local) in {"RabbitListener", f"{package}.RabbitListener"}:
            return True
    return False


_KTOR_ROUTING = {"io.ktor.server.routing", "io.ktor.routing"}
_KTOR_AUTH = {"io.ktor.server.auth", "io.ktor.auth"}


def _ktor_member(cache: DeclarationCache, path: str, identifier: Node) -> str:
    local = node_text(identifier)
    imports = cache.jvm_imports(path)
    if local in imports:
        package, _, name = (imports[local] or "").rpartition(".")
        if package in _KTOR_ROUTING or (package in _KTOR_AUTH and name == "authenticate"):
            return name
        return ""
    wildcards = cache.wildcard_imports(path)
    if local == "authenticate":
        return local if wildcards & _KTOR_AUTH else ""
    return local if wildcards & _KTOR_ROUTING else ""


def _route_extension(cache: DeclarationCache, path: str, function: Node) -> bool:
    receiver = function.child_by_field_name("receiver")
    return receiver is not None and _ktor_member(cache, path, receiver) in {"Route", "Routing"}


def _route_builder(cache: DeclarationCache, path: str, function: Node) -> bool:
    """Match a visible Route extension taking a single Route.() -> Unit block."""
    if (
        function.has_error
        or "private" in _modifiers(function)
        or not _route_extension(cache, path, function)
    ):
        return False
    params = first_child_type(function, {"function_value_parameters"})
    if not params or params.named_child_count != 1:
        return False
    param = params.named_child(0)
    callback = first_child_type(param, {"function_type"})
    if not callback or not _route_extension(cache, path, callback):
        return False
    args = first_child_type(callback, {"function_type_parameters"})
    return bool(
        args
        and args.named_child_count == 0
        and child_text(callback, {"user_type"}) == "Unit"
        and first_child_type(function, {"function_body"})
    )


def _ktor_builders(cache: DeclarationCache, paths: set[str]) -> set[str]:
    """Index uniquely declared builders by their Kotlin import path."""
    builders: dict[str, bool] = {}
    for path in paths:
        root = cache.syntax_root(path)
        header = first_child_type(root, {"package_header"}) if root else None
        if not root or not header:
            continue
        package = child_text(header, {"identifier"})
        for function in root.named_children:
            if function.type != "function_declaration":
                continue
            key = f"{package}.{child_text(function, {'simple_identifier'})}"
            builders[key] = key not in builders and _route_builder(cache, path, function)
    return {name for name, valid in builders.items() if valid}


def _kotlin_scope(node: Node) -> set[str]:
    """Collect bindings that could hide a Kotlin import or standard function."""
    if node.type in {"function_declaration", "lambda_literal"}:
        args = first_child_type(node, {"function_value_parameters", "lambda_parameters"})
        return (
            {child_text(arg, {"simple_identifier"}) for arg in args.named_children}
            if args
            else set()
        )
    names = set()
    for item in node.named_children:
        if item.type == "property_declaration":
            item = first_child_type(item, {"variable_declaration"})
        if item and item.type in {"function_declaration", "variable_declaration"}:
            names.add(child_text(item, {"simple_identifier"}))
    return names


class KtorBindings:
    """Keep builder and lexical binding lookups local to one detection pass."""

    def __init__(self, cache: DeclarationCache, paths: set[str]) -> None:
        self.builders = _ktor_builders(cache, paths)
        self.scopes: dict[Node, set[str]] = {}

    def shadowed(self, call: Node, local: str) -> bool:
        parent = call.parent
        while parent:
            if parent.type in {
                "source_file",
                "statements",
                "class_body",
                "function_declaration",
                "lambda_literal",
            }:
                if parent not in self.scopes:
                    self.scopes[parent] = _kotlin_scope(parent)
                if local in self.scopes[parent]:
                    return True
            parent = parent.parent
        return False


def _with_parameter(call: Node, suffix: Node) -> bool:
    """Only look through with(param) when the parameter has a non-client type."""
    args = first_child_type(suffix, {"value_arguments"})
    if not args or args.named_child_count != 1:
        return False
    argument = args.named_child(0)
    if argument.named_child_count != 1 or argument.named_child(0).type != "simple_identifier":
        return False
    owner = call.parent
    while owner and owner.type != "function_declaration":
        owner = owner.parent
    params = first_child_type(owner, {"function_value_parameters"}) if owner else None
    if params:
        for param in params.named_children:
            if child_text(param, {"simple_identifier"}) == node_text(argument):
                kind = child_text(param, {"user_type"})
                return bool(kind and "Client" not in kind)
    return False


def ktor_route(
    cache: DeclarationCache, unit: CodeUnit, bindings: KtorBindings
) -> EntrypointEvidence | None:
    """Require a trailing verb lambda inside a Ktor routing builder or Route extension."""
    path = unit.location.file_path
    imports = cache.jvm_imports(path)
    node = cache.declaration(unit)
    site = None
    explicit_verb = False
    while node is not None and node.type == "lambda_literal":
        wrapper = node.parent
        suffix = wrapper.parent if wrapper and wrapper.type == "annotated_lambda" else None
        call = suffix.parent if suffix and suffix.type == "call_suffix" else None
        if not suffix or not call or call.type != "call_expression" or call.named_child_count < 2:
            return None
        callee = call.named_child(0)
        local = node_text(callee)
        if callee.type != "simple_identifier" or bindings.shadowed(call, local):
            return None  # Explicit receivers may be HTTP clients.
        name = _ktor_member(cache, path, callee)
        if site is None:
            if name not in {"get", "post", "put", "delete", "patch", "head", "options"}:
                return None
            explicit_verb = local in imports
            site = EntrypointEvidence(
                unit.id,
                "heuristic",
                "ktor.route",
                make_location(call, path),
                details=(("method", name.upper()),),
                unresolved=("runtime_activation",),
            )
        elif name == "routing":
            return site
        elif local == "with" and imports.get(local, "kotlin.with") == "kotlin.with":
            if not explicit_verb or not _with_parameter(call, suffix):
                return None
        elif name not in {"route", "authenticate"} and (
            imports.get(local) not in bindings.builders or suffix.named_child_count != 1
        ):
            return None
        node = call.parent
        while node and node.type in {"statements", "function_body"}:
            node = node.parent
        if node and node.type == "function_declaration":
            return site if _route_extension(cache, path, node) else None
    return None


def _android_component(cache: DeclarationCache, unit: CodeUnit) -> bool:
    """Require an instance method in a component or a conventionally named class."""
    attributes = dict(unit.attributes)
    if attributes.get("java_static") or attributes.get("java_private"):
        return False
    method = cache.declaration(unit)
    if method is None or method.parent is None or method.parent.type != "class_body":
        return False
    if "private" in _modifiers(method):
        return False
    owner = method.parent.parent
    if owner is None:
        return False
    for child in owner.named_children:
        if child.type in {"identifier", "type_identifier"} and node_text(child).endswith(
            "Activity"
        ):
            return True
        if child.type in {"superclass", "delegation_specifier"}:
            base = node_text(child).removeprefix("extends ").split("(", 1)[0].strip()
            if base.rsplit(".", 1)[-1] in _ANDROID_BASES:
                return True
    return False


def _modifiers(method: Node) -> set[str]:
    return {
        node_text(token).casefold()
        for item in method.named_children
        if item.type in {"modifiers", "modifier"}
        for token in (item.named_children if item.type == "modifiers" else [item])
    }


_FUNCTIONS = {"Function", "FunctionName"}
_CONTROLLERS = {"Controller", "ApiController"}
_VB_NAMES = {
    s.casefold(): s for s in _HTTP | _FUNCTIONS | _CONTROLLERS | {"NonAction", "NonController"}
}
_VB_PACKAGES = {s.casefold(): s for s in _MVC | _AZURE}


def _dotnet_names(markers: list[str], *, vb: bool) -> set[str]:
    names = set()
    for marker in markers:
        qualified = marker.removeprefix("[").partition("(")[0].removesuffix("]").strip()
        qualified = (
            qualified.casefold().removeprefix("global.")
            if vb
            else qualified.removeprefix("global::")
        )
        package, _, name = qualified.rpartition(".")
        if vb:
            name = _VB_NAMES.get(name.removesuffix("attribute"), "")
            package = _VB_PACKAGES.get(package, package)
        else:
            name = name.removesuffix("Attribute")
        if not package or package in (_AZURE if name in _FUNCTIONS else _MVC):
            names.add(name)
    return names


def _mvc_attribute_action(method: Node, *, vb: bool) -> bool:
    """Apply the controller and action exclusions before accepting an HTTP attribute."""
    modifiers = _modifiers(method)
    if modifiers & {"private", "protected", "internal", "friend", "static", "shared"}:
        return False
    if first_child_type(method, {"type_parameter_list", "type_parameters"}):
        return False

    owner = method.parent
    if owner and owner.type == "declaration_list":
        owner = owner.parent
    if not owner or owner.type not in {"class_declaration", "class_block", "record_declaration"}:
        return False
    declaration = (
        owner.parent if owner.parent and owner.parent.type == "type_declaration" else owner
    )
    markers = _owned_attributes(owner)
    if vb:
        # VB attaches the class attributes just before the type declaration.
        previous = declaration.prev_named_sibling
        while previous and previous.type in {"attribute_block", "comment", "blank_line"}:
            if previous.type == "attribute_block":
                markers.extend(_attribute_texts(previous))
            previous = previous.prev_named_sibling
    names = _dotnet_names(markers, vb=vb)
    if "NonController" in names:
        return False
    if first_child_type(owner, {"type_parameter_list", "type_parameters"}):
        return False
    access = _modifiers(owner)
    if access & {"abstract", "mustinherit", "internal", "friend", "file"}:
        return False
    container = declaration.parent
    if container and container.type == "declaration_list":
        container = container.parent
    if container and container.type in {
        "class_block",
        "class_declaration",
        "record_declaration",
        "struct_declaration",
        "interface_declaration",
        "structure_block",
        "module_block",
    }:
        return False

    # Retain the standalone attribute heuristic for snippets without a controller.
    name = child_text(owner, {"identifier"})
    if not name.casefold().endswith("controller") and not names & _CONTROLLERS:
        return True
    # A VB class method defaults to Public. A C# class method defaults to private.
    return ("public" in access or "partial" in access) and (vb or "public" in modifiers)


def dotnet_handler(cache: DeclarationCache, unit: CodeUnit, *, vb: bool) -> EntrypointTag | None:
    """Recognize grouped attributes and the optional Attribute suffix."""
    if unit.kind != NodeKind.METHOD:
        return None
    names = _dotnet_names(cache.decorators(unit), vb=vb)
    if names & _FUNCTIONS:
        return api_tag("Azure Function")
    if "NonAction" not in names and names & _HTTP:
        method = cache.declaration(unit)
        if method is not None and _mvc_attribute_action(method, vb=vb):
            return api_tag("ASP.NET Core HTTP handler")
    return None
