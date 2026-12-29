"""Detect entrypoint tags and retain evidence for their source occurrences.

Later detection layers override earlier tags for the same node:

1. Language startup conventions with a generic ``main`` fallback.
2. Language and framework patterns, using declaration and binding facts
   where available.
3. Explicit console and GUI targets from ``pyproject.toml``.
4. Authoritative overrides from ``.trailmark/entrypoints.toml``.

Tags feed attack-surface queries and preanalysis. Evidence retains unresolved
runtime activation; detecting a source declaration does not prove invocation.
See ``docs/entrypoints.md`` for current framework coverage and
``docs/entrypoint-patterns.md`` for detector examples and proposed extensions.
"""

from __future__ import annotations

import dataclasses
import logging
import re
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from trailmark._path_glob import compile_path_glob
from trailmark._paths import lower_suffix
from trailmark.analysis._contract_hooks import record_contract_hooks
from trailmark.analysis._csharp_initializers import record_csharp_initializers
from trailmark.analysis._ecmascript_routes import record_ecmascript_entrypoints
from trailmark.analysis._entrypoint_declarations import HTTP_EXPORT_NAMES, DeclarationCache
from trailmark.analysis._framework_attributes import (
    KtorBindings,
    api_tag,
    dotnet_handler,
    jvm_handler,
    ktor_route,
)
from trailmark.analysis._go_rust_routes import detect_go_rust_entrypoints
from trailmark.analysis._minimal_api import detect_minimal_api
from trailmark.analysis._module_hooks import record_module_hooks
from trailmark.analysis._native_callbacks import detect_native_callbacks
from trailmark.analysis._python_decorators import DecoratorFact, python_decorators
from trailmark.analysis._python_php_entrypoints import detect_python_php_entrypoints
from trailmark.analysis._script_handlers import detect_script_handlers
from trailmark.analysis._script_hooks import SCRIPT_HOOK_SUFFIXES, record_script_hooks
from trailmark.analysis._sql_triggers import record_sql_triggers
from trailmark.analysis._startup import is_main, is_script_entry, selected_mains
from trailmark.analysis._swift_handlers import detect_swift_handlers
from trailmark.analysis.entrypoint_candidates import record_native_initializers
from trailmark.models._parsing import CDeclarationIndex
from trailmark.models.annotations import (
    AssetValue,
    EntrypointKind,
    EntrypointTag,
    TrustLevel,
)
from trailmark.models.edges import CodeEdge, EdgeKind
from trailmark.models.entrypoints import EntrypointEvidence
from trailmark.models.graph import CodeGraph, source_manifests
from trailmark.models.nodes import CodeUnit, NodeKind, NodeOrigin, SourceLocation
from trailmark.parsers._common import node_text

OVERRIDE_FILE = ".trailmark/entrypoints.toml"

# Existing HTTP method conventions are applied to lexical binding evidence.
_PY_HTTP_METHODS = frozenset(
    {"route", "get", "post", "put", "patch", "delete", "head", "options", "websocket", "api_route"}
)
_PY_HTTP_VERBS = frozenset({"get", "post", "put", "patch", "delete", "head", "options", "trace"})
_PY_DJANGO_VIEWS = {
    "rest_framework.decorators.api_view",
    "django.views.decorators.http.require_http_methods",
    "django.views.decorators.http.require_GET",
    "django.views.decorators.http.require_POST",
    "django.views.decorators.http.require_safe",
}

# @click.command / @click.group / @typer_app.command
_PY_CLI_DECORATOR = re.compile(
    r"^\s*@\s*(click\.(command|group)|[A-Za-z_][\w.]*\.command)\s*\(",
)

_PY_CELERY_TASKS = {
    "celery.shared_task",
    "celery.Celery().task",
    "celery.current_app.task",
    "celery.task",
}

# Rust proc-macro handler attributes: #[get("/")], #[post("/")], etc.
_RS_HTTP_ATTR = re.compile(
    r"^\s*#\[\s*(?:(?:actix_web|rocket)\s*::\s*)?"
    r"(?:get|post|put|delete|patch|head|options|connect|trace|route)\s*\(",
)

# Rust #[tokio::main] / #[async_std::main] / #[actix_web::main]
_RS_ASYNC_MAIN_ATTR = re.compile(r"^\s*#\[\s*\w+\s*::\s*main\s*(?:\(|\])")

# Rust FFI export: #[no_mangle] or `pub extern "C" fn`
_RS_NO_MANGLE = re.compile(
    r"^\s*#\[\s*(?:unsafe\s*\(\s*)?(?:no_mangle|export_name\s*=\s*"
    r'"[^"\\]*(?:\\.[^"\\]*)*")\s*\)?\s*\]\s*$'
)
_RS_EXTERN_C_FN = re.compile(r"\bpub\s+(?:unsafe\s+)?extern\s+\"C\"\s+fn\b")

# NestJS HTTP, server-sent event and WebSocket handlers receive client traffic.
_JS_NEST_DECORATOR = re.compile(
    r"^\s*@\s*(Get|Post|Put|Delete|Patch|Options|Head|All|Sse|SubscribeMessage)\s*\(",
)
_JS_NEST_MESSAGE = re.compile(r"^\s*@\s*(MessagePattern|EventPattern)\s*\(")

# PHP — Symfony Route attribute (PHP 8+)
_PHP_ROUTE_ATTR = re.compile(
    r"^\s*#\[\s*(?:\\?Symfony\\Component\\Routing\\(?:Attribute|Annotation)\\)?Route\s*\("
)

# PHP — Old-style annotation comments: @Route("/path")
_PHP_ROUTE_ANNOTATION = re.compile(r"^\s*\*\s*@Route\s*\(")

# Cairo/StarkNet attributes
_CAIRO_CONTRACT_ATTR = re.compile(
    r"^\s*#\[\s*(external|view|l1_handler|constructor)\b",
)

_YESOD_HANDLER = re.compile(r"(?:get|post|put|patch|delete|head|options)[A-Z]\w*R")


# Objective-C — AppDelegate lifecycle selectors on UIApplicationDelegate
_OBJC_APP_DELEGATE_SELECTORS = frozenset(
    {
        "application:didFinishLaunchingWithOptions:",
        "application:openURL:options:",
        "application:continueUserActivity:restorationHandler:",
        "application:performFetchWithCompletionHandler:",
        "application:didReceiveRemoteNotification:",
        "application:didReceiveRemoteNotification:fetchCompletionHandler:",
        "application:performActionForShortcutItem:completionHandler:",
    }
)

# Dart — `@pragma('vm:entry-point')` marks native-callable functions,
# often FFI or platform-channel callback targets. These are attacker-
# reachable from the host platform.
_DART_VM_ENTRY_POINT = re.compile(
    r"^\s*@\s*pragma\s*\(\s*['\"]vm:entry-point['\"]\s*(?!,\s*false\b)(?=[,)])",
)

# C / C++ — explicit library export markers on the signature line.
#   extern "C" ...             (C++ C-linkage declaration)
#   __attribute__((visibility("default")))
#   __declspec(dllexport)
_C_EXPORT_MARKERS = re.compile(
    r'\bextern\s+"C"'
    r'|(?:(?:gnu|clang)::)?(?:visibility|__visibility__)\s*\(\s*"default"\s*\)'
    r"|__declspec\s*\(\s*dllexport\s*\)",
)

_KIND_BY_NAME = {k.value: k for k in EntrypointKind}
_TRUST_BY_NAME = {t.value: t for t in TrustLevel}
_ASSET_BY_NAME = {a.value: a for a in AssetValue}


def detect_entrypoints(graph: CodeGraph, root_path: str) -> dict[str, EntrypointTag]:
    """Return detected entrypoints for ``graph`` rooted at ``root_path``.

    Callers typically merge the result into ``graph.entrypoints``:

        graph.entrypoints.update(detect_entrypoints(graph, path))

    Detection may update node attributes with Solidity override metadata.
    The returned tags are not added to ``graph.entrypoints`` by this function.

    Args:
        graph: The parsed code graph.
        root_path: Absolute or repository-relative path the parser walked.

    Returns:
        Mapping of node id -> EntrypointTag. Empty dict if no entrypoints
        are detected.
    """
    # Priority (least to most specific, later layers override earlier):
    #   1. Program startup functions.
    #   2. Framework registrations and declaration markers.
    #   3. Console and GUI script targets in pyproject.toml.
    #   4. Override file — hand-curated, authoritative.
    cache = _SourceCache(graph.language, graph._parse_state.c_declarations)  # noqa: SLF001
    detected: dict[str, EntrypointTag] = {}
    mains = _detect_main_functions(graph, cache.declarations)
    frameworks = _detect_framework_entrypoints(graph, cache, mains)
    for tags, rule in ((mains, "main_name"), (frameworks, "source_pattern")):
        detected.update(tags)
        for node_id, tag in tags.items():
            graph.add_entrypoint_evidence(_tag_evidence(graph.nodes[node_id], tag, rule))
    for selected, root in _configuration_scopes(graph, root_path):
        repo_root = _find_repo_root(root)
        for tags in (
            _detect_pyproject_scripts(selected, repo_root),
            _load_override_file(selected, repo_root),
        ):
            detected.update(tags)
        graph.entrypoint_evidence.update(selected.entrypoint_evidence)
    return detected


def _tag_evidence(unit: CodeUnit, tag: EntrypointTag, rule: str) -> EntrypointEvidence:
    """Keep launch assumptions distinct from framework registration evidence."""
    unresolved = ["runtime_activation"]
    if rule == "main_name" and unit.name == "<top-level>":
        rule = "csharp.top_level"
        unresolved.append("project_membership")
    elif rule == "main_name" and lower_suffix(unit.location.file_path) == ".java":
        rule = "java.main"
        flags = dict(unit.attributes)
        unresolved.append("classpath")
        if (
            not unit.parameters
            or not flags.get("java_static")
            or flags.get("java_package_private")
            or flags.get("java_protected")
        ):
            unresolved.append("launcher_version")
        if not flags.get("java_static"):
            unresolved.append("instance_construction")
        if flags.get("java_native"):
            unresolved.append("native_implementation")
    return EntrypointEvidence(
        unit.id,
        "heuristic",
        rule,
        unit.location,
        details=(("kind", tag.kind.value), ("description", tag.description)),
        unresolved=tuple(unresolved),
    )


def _configuration_scopes(graph: CodeGraph, root_path: str) -> list[tuple[CodeGraph, Path]]:
    """Evaluate local manifests against their selected root's identities."""
    manifests = source_manifests(graph)
    if not manifests:
        return [(graph, Path(root_path).resolve())]
    result = []
    for manifest in manifests:
        roots = manifest.get("roots")
        if not isinstance(roots, list):
            continue
        for root in roots:
            if not isinstance(root, dict):
                continue
            files = manifest.get("files", [])
            selected = (
                {
                    item["path"]
                    for item in files
                    if isinstance(item, dict)
                    and item.get("root") == root["name"]
                    and item.get("status") == "inspected"
                }
                if isinstance(files, list)
                else set()
            )
            nodes = {
                key: unit
                for key, unit in graph.nodes.items()
                if unit.location.file_path in selected
            }
            result.append((CodeGraph(nodes=nodes, language=graph.language), Path(root["path"])))
    covered = {node_id for selected, _root in result for node_id in selected.nodes}
    uncovered = {node_id: unit for node_id, unit in graph.nodes.items() if node_id not in covered}
    if uncovered:
        result.append(
            (CodeGraph(nodes=uncovered, language=graph.language), Path(root_path).resolve())
        )
    grouped: dict[Path, CodeGraph] = {}
    for selected, root in result:
        grouped.setdefault(_find_repo_root(root), CodeGraph(language=graph.language)).nodes.update(
            selected.nodes
        )
    return [(selected, root) for root, selected in grouped.items()]


def _detect_framework_entrypoints(
    graph: CodeGraph, cache: _SourceCache, mains: dict[str, EntrypointTag]
) -> dict[str, EntrypointTag]:
    """Find framework markers and narrow startup candidates before recording evidence.

    Covers Python web/task/CLI decorators, Rust handler/FFI attributes,
    and Solidity visibility. Dispatch uses the source extension; shared C and
    Objective-C headers also use the node kind to select a detector.
    """
    cache.owners = {e.target_id: e.source_id for e in graph.edges if e.kind == EdgeKind.CONTAINS}
    for edge in graph.edges:
        if edge.kind == EdgeKind.INHERITS:
            cache.bases.setdefault(edge.source_id, []).append(edge.target_id)
    # Use file extensions even for mixed-language and manually merged graphs.
    paths = {u.location.file_path for u in graph.nodes.values()}
    extensions = {lower_suffix(path) for path in paths}
    if ".sql" in extensions:
        record_sql_triggers(graph)
    if extensions & {".kt", ".kts"}:
        cache.ktor = KtorBindings(
            cache.declarations, {p for p in paths if lower_suffix(p) in {".kt", ".kts"}}
        )
    result = (
        detect_python_php_entrypoints(
            graph, cache.declarations, cache.bases, cache._python_decorators
        )
        if extensions & {".py", ".php", ".phtml"}
        else {}
    )
    for node_id, unit in graph.nodes.items():
        if unit.kind not in {NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.PROCEDURE}:
            continue
        path = unit.location.file_path
        if not path:
            continue

        if graph._parse_state.native_initializers:
            record_native_initializers(graph, unit)
        tag = _detect_for_unit(cache, unit, path, graph)
        if tag is not None:
            result[node_id] = tag
        if lower_suffix(path) in {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"}:
            _record_module_exports(graph, unit, cache)
    if extensions & {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"}:
        record_ecmascript_entrypoints(graph, cache.declarations, result)
    if extensions & {".go", ".rs"}:
        result.update(detect_go_rust_entrypoints(graph, cache.declarations))
    if extensions & {".go", ".erl"}:
        record_module_hooks(graph, cache.declarations, cache.owners)
    if extensions & {".c", ".cpp", ".cc", ".cxx"}:
        result.update(detect_native_callbacks(graph, cache.declarations))
    if ".cs" in extensions:
        record_csharp_initializers(graph, cache.declarations, cache.owners, cache.bases)
        result.update(detect_minimal_api(graph, cache.declarations))
    if ".swift" in extensions:
        result.update(detect_swift_handlers(graph, cache.declarations, cache.owners, mains))
    if extensions & {".jl", ".r", ".pl", ".pm", ".ps1", ".psm1"}:
        result.update(detect_script_handlers(graph, cache.declarations))
    if extensions & SCRIPT_HOOK_SUFFIXES:
        record_script_hooks(graph, cache.declarations)
    _annotate_overridden_solidity_entrypoints(graph, result)
    record_contract_hooks(graph)
    _record_python_decorators(graph, cache)
    return result


def _record_module_exports(graph: CodeGraph, unit: CodeUnit, cache: _SourceCache) -> None:
    for fact in cache.declarations.module_exports(unit):
        graph.add_entrypoint_evidence(
            EntrypointEvidence(
                unit.id,
                "declaration",
                "module_export",
                fact.location,
                symbol=fact.name,
                details=(("indirect", fact.indirect),),
                unresolved=("export_value", "runtime_activation")
                if fact.indirect
                else ("runtime_activation",),
            )
        )


def _celery_task(fact: DecoratorFact) -> bool:
    """Use the binding at this site, including project-specific task registrars."""
    if fact.receiver_binding in {"import_name", "import_module"}:
        # Projects often export their configured application or a task wrapper.
        return fact.consumer_path in _PY_CELERY_TASKS or (
            fact.member_access and fact.method == "task"
        )
    # A local class named celery can have exactly the same qualified name.
    return fact.receiver_binding == "call_result" and fact.consumer_path in _PY_CELERY_TASKS


def _unresolved_task(fact: DecoratorFact) -> bool:
    """Keep a possible task registration even without a route-shaped argument."""
    return fact.receiver_binding in {"ambiguous", "parameter", "unbound"} and (
        fact.method == "shared_task"
        or (fact.member_access and fact.method == "task")
        or bool(fact.possible_imports & _PY_CELERY_TASKS)
    )


def _record_python_decorators(graph: CodeGraph, cache: _SourceCache) -> None:
    if not cache._python_decorators:
        return  # Nothing below runs without decorator facts; skip hashing every edge.
    edges = set(graph.edges)
    units = {
        (unit.location.file_path, unit.location.start_line, unit.location.start_col): unit
        for unit in graph.nodes.values()
        if unit.kind in {NodeKind.FUNCTION, NodeKind.METHOD}
    }
    owners = {
        edge.target_id: edge.source_id for edge in graph.edges if edge.kind == EdgeKind.CONTAINS
    }
    for path, facts in cache._python_decorators.items():
        for fact in facts:
            unit = units.get((path, fact.handler_line, fact.handler_col))
            if unit is None or (
                fact.disposition == "non_path_decorator" and not _unresolved_task(fact)
            ):
                continue
            source = owners.get(unit.id)
            details = (
                ("consumer_path", fact.consumer_path),
                ("receiver_binding", fact.receiver_binding),
                ("decorator_method", fact.method),
                ("path", fact.path),
                ("reason", fact.reason),
            )
            graph.add_entrypoint_evidence(
                EntrypointEvidence(
                    unit.id,
                    "heuristic" if fact.disposition == "path_decorator" else "reference",
                    "python.decorator",
                    fact.location,
                    source_id=source,
                    details=details,
                    arguments=fact.arguments,
                    unresolved=("registrar_semantics", "runtime_activation"),
                )
            )
            if source is not None:
                edge = CodeEdge(
                    source,
                    unit.id,
                    EdgeKind.REFERENCES,
                    location=fact.location,
                    attributes=(("reference_context", "decorator"), *details),
                )
                if edge not in edges:
                    edges.add(edge)
                    graph.edges.append(edge)


def _detect_for_unit(
    cache: _SourceCache, unit: CodeUnit, path: str, graph: CodeGraph
) -> EntrypointTag | None:
    extension = lower_suffix(path)
    if unit.name in {"<script>", "<chunk>"} and is_script_entry(unit, extension):
        return EntrypointTag(
            EntrypointKind.USER_INPUT,
            TrustLevel.UNTRUSTED_EXTERNAL,
            "Command-line script body",
            AssetValue.MEDIUM,
        )
    if extension == ".sql" and "sql_signature" in dict(unit.attributes):
        return EntrypointTag(
            EntrypointKind.DATABASE,
            TrustLevel.SEMI_TRUSTED_EXTERNAL,
            "SQL stored routine",
            AssetValue.MEDIUM,
        )
    if extension in {".cs", ".vb"}:
        return dotnet_handler(cache.declarations, unit, vb=extension == ".vb")
    if extension in {".kt", ".kts"}:
        if unit.name.startswith("$lambda@"):
            if cache.ktor and (site := ktor_route(cache.declarations, unit, cache.ktor)):
                graph.add_entrypoint_evidence(site)
                return api_tag("Ktor route handler")
            return None
        return jvm_handler(cache.declarations, unit, kotlin=True)
    if extension == ".java":
        return _detect_java(
            cache, unit, path, servlet_callback=_java_servlet_callback(graph, unit, cache)
        )
    if extension == ".h" and unit.kind == NodeKind.METHOD:
        return _detect_objc(unit)
    if extension == ".zig" and dict(unit.attributes).get("zig_export"):
        return api_tag("Zig exported function")
    if (
        extension == ".lean"
        and dict(unit.attributes).get("lean_export")
        and _unit_attr(unit, "lean_declaration") in {"def", "opaque", "abbrev"}
    ):
        return api_tag("Lean exported function")
    if (
        extension == ".lua"
        and Path(path).name == "main.lua"
        and unit.kind == NodeKind.METHOD
        and unit.id.endswith(f":love.{unit.name}")
        and unit.name
        in {
            "load",
            "run",
            "update",
            "draw",
            "quit",
            "resize",
            "focus",
            "keypressed",
            "keyreleased",
            "textinput",
            "mousepressed",
            "mousereleased",
            "touchpressed",
            "gamepadpressed",
            "filedropped",
            "directorydropped",
        }
    ):
        return api_tag("LÖVE application callback")
    if extension == ".ak" and _unit_attr(unit, "aiken_handler"):
        return api_tag("Aiken validator handler")
    if detector := _SOURCE_DETECTORS.get(extension):
        return detector(cache, unit, path)
    if detector := _UNIT_DETECTORS.get(extension):
        return detector(unit)
    return None


def _detect_python(
    cache: _SourceCache,
    unit: CodeUnit,
    path: str,
) -> EntrypointTag | None:
    consumers = set()
    celery_task = False
    for fact in cache.python_decorators(path):
        if fact.handler_line != unit.location.start_line or (
            unit.location.start_col is not None and fact.handler_col != unit.location.start_col
        ):
            continue
        if fact.consumer_path == "pyramid.view.view_config":
            return api_tag("Pyramid view configuration decorator")
        if fact.consumer_path in _PY_DJANGO_VIEWS:
            return api_tag("Django view decorator")
        if (
            fact.consumer_path == "rest_framework.decorators.action"
            and unit.kind == NodeKind.METHOD
        ):
            return api_tag("Django REST Framework viewset action")
        if (
            fact.member_access
            and fact.method in _PY_HTTP_METHODS
            and fact.disposition != "non_path_decorator"
        ):
            return api_tag("Python HTTP route decorator")
        if fact.consumer_path is not None:
            consumers.add(fact.consumer_path)
            celery_task = celery_task or _celery_task(fact)
    decorators = cache.declarations.decorators(unit)
    if consumers.intersection(
        {"click.command", "click.group", "typer.Typer().command", "typer.Typer().callback"}
    ) or any(_PY_CLI_DECORATOR.match(line) for line in decorators):
        return EntrypointTag(
            kind=EntrypointKind.USER_INPUT,
            trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
            description="Python CLI command (Click/Typer)",
            asset_value=AssetValue.MEDIUM,
        )
    if celery_task:
        return EntrypointTag(
            kind=EntrypointKind.THIRD_PARTY,
            trust_level=TrustLevel.SEMI_TRUSTED_EXTERNAL,
            description="Python task queue handler (Celery)",
            asset_value=AssetValue.MEDIUM,
        )
    if unit.kind == NodeKind.METHOD:
        owner = cache.owners.get(unit.id, "")
        # Application-specific base classes often sit between the view and the
        # framework. Follow only the parser's bindings, including across files.
        pending = list(cache.bases.get(owner, ()))
        seen = set()
        while pending:
            base = pending.pop()
            if base in seen:
                continue
            seen.add(base)
            if tag := _python_handler_method(unit, base):
                return tag
            pending.extend(cache.bases.get(base, ()))
    if (
        unit.kind == NodeKind.FUNCTION
        and unit.name == "lambda_handler"
        and unit.id.endswith(":lambda_handler")
        and [p.name for p in unit.parameters] == ["event", "context"]
    ):
        return api_tag("AWS Lambda handler")
    return None


def _python_handler_method(unit: CodeUnit, base: str) -> EntrypointTag | None:
    """Use the parser's resolved base, so aliases work and local lookalikes do not."""
    if unit.name in _PY_HTTP_VERBS:
        if base.startswith(("django.views.", "rest_framework.")) and base.endswith("View"):
            return api_tag("Django class-based view")
        if base == "flask.views.MethodView":
            return api_tag("Flask MethodView handler")
        if base == "starlette.endpoints.HTTPEndpoint":
            return api_tag("Starlette HTTP endpoint")
        if base == "aiohttp.web.View":
            return api_tag("aiohttp class-based view")
    if (
        base.startswith("rest_framework.viewsets.")
        and base.endswith("ViewSet")
        and unit.name in {"list", "create", "retrieve", "update", "partial_update", "destroy"}
    ):
        return api_tag("Django REST Framework viewset action")
    if (
        re.search(r"_pb2_grpc[.:]\w+Servicer$", base)
        and unit.name[:1].isupper()
        and len(unit.parameters) == 2
        and unit.parameters[-1].name in {"context", "_context", "unused_context", "ctx"}
    ):
        return api_tag("gRPC servicer method")
    return None


def _detect_rust(
    cache: _SourceCache,
    unit: CodeUnit,
    path: str,
) -> EntrypointTag | None:
    decorators = cache.declarations.decorators(unit)
    signature = cache.declarations.signature(unit)

    for line in decorators:
        if _RS_HTTP_ATTR.match(line):
            return EntrypointTag(
                kind=EntrypointKind.API,
                trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
                description="Rust HTTP handler attribute",
                asset_value=AssetValue.HIGH,
            )
        if _RS_NO_MANGLE.match(line):
            return EntrypointTag(
                kind=EntrypointKind.API,
                trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
                description="Rust FFI export (#[no_mangle])",
                asset_value=AssetValue.HIGH,
            )
        if _RS_ASYNC_MAIN_ATTR.match(line) and is_main(unit, cache.declarations):
            return EntrypointTag(
                kind=EntrypointKind.USER_INPUT,
                trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
                description="Rust async main (tokio/actix/async-std)",
                asset_value=AssetValue.HIGH,
            )
    if signature and _RS_EXTERN_C_FN.search(signature):
        return EntrypointTag(
            kind=EntrypointKind.API,
            trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
            description='Rust FFI export (pub extern "C")',
            asset_value=AssetValue.HIGH,
        )
    return None


def _detect_solidity(
    cache: _SourceCache,
    unit: CodeUnit,
    path: str,
) -> EntrypointTag | None:
    del cache, path
    attributes = dict(unit.attributes)
    if attributes.get("solidity_container_kind") == "interface":
        return None
    if unit.name == "constructor" and attributes.get("solidity_container_kind") == "contract":
        return api_tag("Solidity deployment constructor")
    if unit.name in {"fallback", "receive"}:
        return EntrypointTag(
            kind=EntrypointKind.API,
            trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
            description="Solidity fallback/receive",
            asset_value=AssetValue.HIGH,
        )
    if attributes.get("solidity_visibility") in {"external", "public"}:
        return EntrypointTag(
            kind=EntrypointKind.API,
            trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
            description="Solidity external/public function",
            asset_value=AssetValue.HIGH,
        )
    return None


def _annotate_overridden_solidity_entrypoints(
    graph: CodeGraph,
    detected: dict[str, EntrypointTag],
) -> None:
    """Annotate base implementations shadowed by a derived Solidity contract."""
    containers: dict[str, str] = {}
    for edge in graph.edges:
        if edge.kind == EdgeKind.CONTAINS and edge.target_id in graph.nodes:
            unit = graph.nodes[edge.target_id]
            if unit.kind is NodeKind.METHOD and lower_suffix(unit.location.file_path) == ".sol":
                containers[edge.target_id] = edge.source_id

    methods: dict[tuple[str, tuple[str, ...]], dict[str, str]] = {}
    for method_id, contract_id in containers.items():
        unit = graph.nodes[method_id]
        signature = (
            unit.name,
            tuple(p.type_ref.name if p.type_ref else "" for p in unit.parameters),
        )
        methods.setdefault(signature, {})[contract_id] = method_id

    bases: dict[str, set[str]] = {}
    for edge in graph.edges:
        if edge.kind == EdgeKind.INHERITS:
            bases.setdefault(edge.source_id, set()).add(edge.target_id)

    for by_contract in methods.values():
        for derived, method_id in by_contract.items():
            if method_id not in detected:
                continue
            stack = list(bases.get(derived, ()))
            visited: set[str] = set()
            while stack:
                base = stack.pop()
                if base in visited:
                    continue
                visited.add(base)
                base_method = by_contract.get(base)
                if base_method is not None:
                    _append_overridden_by(graph, base_method, method_id)
                stack.extend(bases.get(base, ()))


def _append_overridden_by(graph: CodeGraph, base_method: str, derived_method: str) -> None:
    unit = graph.nodes.get(base_method)
    if unit is None:
        return
    attributes = dict(unit.attributes)
    current = attributes.get("solidity_overridden_by")
    current_text = current if isinstance(current, str) else ""
    existing = {item.strip() for item in current_text.split(",") if item.strip()}
    existing.add(derived_method)
    attributes["solidity_overridden_by"] = ",".join(sorted(existing))
    graph.nodes[base_method] = dataclasses.replace(unit, attributes=tuple(attributes.items()))


def _detect_js_ts(
    cache: _SourceCache,
    unit: CodeUnit,
    path: str,
) -> EntrypointTag | None:
    exports = cache.declarations.module_exports(unit)
    route_tag = _detect_file_route({fact.name for fact in exports}, path)
    if route_tag is not None:
        return route_tag

    # Lambda configuration names the export, even when the local name differs.
    if any(fact.name in {"handler", "lambdaHandler"} and not fact.indirect for fact in exports):
        return EntrypointTag(
            kind=EntrypointKind.API,
            trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
            description="AWS Lambda handler",
            asset_value=AssetValue.HIGH,
        )

    # NestJS decorators on methods.
    if unit.kind != NodeKind.METHOD:
        return None
    for line in cache.declarations.decorators(unit):
        if match := _JS_NEST_DECORATOR.match(line):
            return EntrypointTag(
                kind=EntrypointKind.API,
                trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
                description=(
                    "NestJS WebSocket handler"
                    if match.group(1) == "SubscribeMessage"
                    else "NestJS controller method"
                ),
                asset_value=AssetValue.HIGH,
            )
        if _JS_NEST_MESSAGE.match(line):
            return EntrypointTag(
                kind=EntrypointKind.THIRD_PARTY,
                trust_level=TrustLevel.SEMI_TRUSTED_EXTERNAL,
                description="NestJS microservice message handler",
                asset_value=AssetValue.MEDIUM,
            )
    return None


def _detect_file_route(exported_names: set[str], path: str) -> EntrypointTag | None:
    """Retain file-route conventions without attributing a framework or activation."""
    normalized = path.replace("\\", "/")
    basename = normalized.rsplit("/", 1)[-1]
    if (
        basename.startswith("route.") or basename in {"+server.ts", "+server.js"}
    ) and exported_names & HTTP_EXPORT_NAMES:
        return EntrypointTag(
            kind=EntrypointKind.API,
            trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
            description="HTTP-method export in route module (convention)",
            asset_value=AssetValue.HIGH,
        )
    if "/pages/api/" in normalized and exported_names & {"handler", "default"}:
        return EntrypointTag(
            kind=EntrypointKind.API,
            trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
            description="Exported handler in API directory (convention)",
            asset_value=AssetValue.HIGH,
        )
    return None


def _java_servlet_callback(graph: CodeGraph, unit: CodeUnit, cache: _SourceCache) -> bool:
    if (
        unit.kind != NodeKind.METHOD
        or dict(unit.attributes).get("java_static")
        or dict(unit.attributes).get("java_private")
        or len(unit.parameters) != 2
        or unit.return_type is None
        or unit.return_type.name != "void"
    ):
        return False
    types = [
        p.type_ref.name.rsplit(".", 1)[-1] if p.type_ref is not None else ""
        for p in unit.parameters
    ]
    if types != ["HttpServletRequest", "HttpServletResponse"]:
        return False
    pending = [cache.owners.get(unit.id, "")]
    seen = set()
    while pending:
        owner = pending.pop()
        if owner in seen:
            continue
        seen.add(owner)
        declaration = graph.nodes.get(owner)
        if (
            declaration is not None
            and dict(declaration.attributes).get("java_servlet_base") is True
        ):
            return True
        pending.extend(cache.bases.get(owner, ()))
    return False


def _detect_java(
    cache: _SourceCache,
    unit: CodeUnit,
    path: str,
    *,
    servlet_callback: bool = False,
) -> EntrypointTag | None:
    if tag := jvm_handler(cache.declarations, unit, kotlin=False):
        return tag
    # Servlet convention: method names doGet/doPost/... on an HttpServlet.
    if servlet_callback and unit.name in {
        "doGet",
        "doPost",
        "doPut",
        "doDelete",
        "doHead",
        "doOptions",
        "doTrace",
        "service",
    }:
        return EntrypointTag(
            kind=EntrypointKind.API,
            trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
            description="HttpServlet method",
            asset_value=AssetValue.HIGH,
        )
    return None


def _detect_php(
    cache: _SourceCache,
    unit: CodeUnit,
    path: str,
) -> EntrypointTag | None:
    decorators = cache.declarations.decorators(unit)
    for line in decorators:
        if _PHP_ROUTE_ATTR.match(line) or _PHP_ROUTE_ANNOTATION.match(line):
            return EntrypointTag(
                kind=EntrypointKind.API,
                trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
                description="Symfony Route attribute",
                asset_value=AssetValue.HIGH,
            )
    return None


def _detect_cairo(
    cache: _SourceCache,
    unit: CodeUnit,
    path: str,
) -> EntrypointTag | None:
    if dict(unit.attributes).get("cairo_abi") is True:
        return EntrypointTag(
            kind=EntrypointKind.API,
            trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
            description="Cairo/StarkNet embedded ABI method",
            asset_value=AssetValue.HIGH,
        )
    decorators = cache.declarations.decorators(unit)
    for line in decorators:
        if _CAIRO_CONTRACT_ATTR.match(line):
            return EntrypointTag(
                kind=EntrypointKind.API,
                trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
                description="Cairo/StarkNet contract entrypoint",
                asset_value=AssetValue.HIGH,
            )
    return None


def _detect_circom(
    cache: _SourceCache,
    unit: CodeUnit,
    path: str,
) -> EntrypointTag | None:
    """Tag the synthetic callable emitted for a circuit's main component."""
    del cache, path
    if unit.name == "main" and unit.origin == NodeOrigin.SYNTHETIC:
        return EntrypointTag(
            kind=EntrypointKind.USER_INPUT,
            trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
            description="Circom circuit main component",
            asset_value=AssetValue.HIGH,
        )
    return None


def _detect_masm(
    cache: _SourceCache,
    unit: CodeUnit,
    path: str,
) -> EntrypointTag | None:
    role = _unit_attr(unit, "masm_role")
    if role == "program":
        return EntrypointTag(
            kind=EntrypointKind.USER_INPUT,
            trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
            description="Miden Assembly program begin block",
            asset_value=AssetValue.HIGH,
        )
    if role == "public":
        return EntrypointTag(
            kind=EntrypointKind.API,
            trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
            description="Miden Assembly exported procedure",
            asset_value=AssetValue.MEDIUM,
        )
    return None


def _detect_haskell(
    cache: _SourceCache,
    unit: CodeUnit,
    path: str,
) -> EntrypointTag | None:
    if unit.kind != NodeKind.FUNCTION or not unit.id.endswith(f":{unit.name}"):
        return None
    if unit.name == "main":
        return EntrypointTag(
            kind=EntrypointKind.USER_INPUT,
            trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
            description="Haskell main",
            asset_value=AssetValue.HIGH,
        )
    if _YESOD_HANDLER.fullmatch(unit.name) or (
        unit.return_type and "Server" in unit.return_type.name
    ):
        return cache.haskell_handler(unit)
    return None


def _detect_erlang(
    cache: _SourceCache,
    unit: CodeUnit,
    path: str,
) -> EntrypointTag | None:
    """Specialize exported functions by the file's declared OTP behaviours."""
    attributes = dict(unit.attributes)
    if not attributes.get("erlang_exported"):
        return None
    callback = unit.name, attributes.get("erlang_arity")
    if callback in {
        ("handle_call", 3),
        ("handle_cast", 2),
        ("handle_info", 2),
    } and "gen_server" in cache.behaviours(path):
        return EntrypointTag(
            EntrypointKind.THIRD_PARTY,
            TrustLevel.SEMI_TRUSTED_EXTERNAL,
            "OTP gen_server message callback",
            AssetValue.MEDIUM,
        )
    if callback in {
        ("init", 2),
        ("websocket_handle", 2),
    } and "cowboy_websocket" in cache.behaviours(path):
        return api_tag("Cowboy WebSocket handler")
    if callback == ("init", 2) and "cowboy_handler" in cache.behaviours(path):
        return api_tag("Cowboy request handler")
    return EntrypointTag(
        kind=EntrypointKind.API,
        trust_level=TrustLevel.SEMI_TRUSTED_EXTERNAL,
        description="Erlang -export declaration",
        asset_value=AssetValue.MEDIUM,
    )


def _detect_swift(
    cache: _SourceCache,
    unit: CodeUnit,
    path: str,
) -> EntrypointTag | None:
    """Detect an explicit type main method declared inside a Swift @main type."""
    if unit.kind == NodeKind.METHOD and unit.parameters:
        first = unit.parameters[0].type_ref
        if (
            first
            and (
                (
                    unit.name in {"applicationDidFinishLaunching", "applicationWillFinishLaunching"}
                    and first.name == "Notification"
                    and cache.declarations.swift_labels(unit) == ("_",)
                )
                or (
                    unit.name == "application"
                    and first.name == "NSApplication"
                    and cache.declarations.swift_labels(unit)
                    in {("_", "openFile"), ("_", "openFiles"), ("_", "open")}
                )
            )
            and cache.declarations.swift_app_delegate(unit)
        ):
            return api_tag("Swift NSApplicationDelegate lifecycle method")
        if (
            first
            and unit.name == "application"
            and first.name == "UIApplication"
            and cache.declarations.swift_labels(unit)
            in {
                ("_", "open", "options"),
                ("_", "didFinishLaunchingWithOptions"),
                ("_", "didRegisterForRemoteNotificationsWithDeviceToken"),
                ("_", "didFailToRegisterForRemoteNotificationsWithError"),
                ("_", "configurationForConnecting", "options"),
                ("_", "continue", "restorationHandler"),
                ("_", "didReceiveRemoteNotification"),
                ("_", "didReceiveRemoteNotification", "fetchCompletionHandler"),
                ("_", "performActionFor", "completionHandler"),
            }
        ):
            return api_tag("Swift UIApplicationDelegate lifecycle method")
        if (
            first
            and unit.name == "scene"
            and first.name == "UIScene"
            and cache.declarations.swift_labels(unit)
            in {
                ("_", "openURLContexts"),
                ("_", "continue"),
                ("_", "willConnectTo", "options"),
            }
        ):
            return api_tag("Swift UISceneDelegate lifecycle method")
    if cache.declarations.is_swift_main(unit):
        return EntrypointTag(
            kind=EntrypointKind.USER_INPUT,
            trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
            description="Swift @main app entrypoint",
            asset_value=AssetValue.HIGH,
        )
    return None


def _detect_ruby(
    cache: _SourceCache,
    unit: CodeUnit,
    path: str,
) -> EntrypointTag | None:
    """Match Sinatra blocks and public instance callbacks."""
    attributes = dict(unit.attributes)
    if attributes.get("ruby_sinatra_verb"):
        return api_tag("Sinatra route block")
    if (
        unit.kind != NodeKind.METHOD
        or attributes.get("ruby_receiver") != "instance"
        or attributes.get("ruby_visibility") != "public"
    ):
        return None
    if attributes.get("ruby_controller") is True and unit.name != "initialize":
        return api_tag("Rails controller action")
    if unit.name == "call" and len(unit.parameters) == 1 and unit.parameters[0].name == "env":
        return api_tag("Rack call(env) handler")
    if unit.name == "perform":
        owner = cache.owners.get(unit.id, "")
        active_job = any(
            base.endswith((":ApplicationJob", ":ActiveJob::Base"))
            for base in cache.bases.get(owner, [])
        )
        if attributes.get("ruby_worker") is True or active_job:
            return EntrypointTag(
                kind=EntrypointKind.THIRD_PARTY,
                trust_level=TrustLevel.SEMI_TRUSTED_EXTERNAL,
                description="Rails Active Job perform method"
                if active_job
                else "Sidekiq worker perform method",
                asset_value=AssetValue.MEDIUM,
            )
    return None


def _detect_c_cpp(
    cache: _SourceCache,
    unit: CodeUnit,
    path: str,
) -> EntrypointTag | None:
    """Detect C / C++ library exports by explicit linkage markers.

    Matches ``extern "C"``, ``__attribute__((visibility("default")))``,
    and ``__declspec(dllexport)`` belonging to the declaration.
    Enclosing ``extern "C"`` blocks also apply to their functions.
    Plain non-``static`` functions in headers are NOT flagged by default
    because that inversion ("everything not static is exported") is too
    broad for audit purposes — use the override file for projects where
    that's the intent.
    """
    if any(_C_EXPORT_MARKERS.match(marker) for marker in cache.declarations.c_export_markers(unit)):
        return EntrypointTag(
            kind=EntrypointKind.API,
            trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
            description='C/C++ exported symbol (extern "C" / visibility / dllexport)',
            asset_value=AssetValue.HIGH,
        )
    return None


def _detect_dart(
    cache: _SourceCache,
    unit: CodeUnit,
    path: str,
) -> EntrypointTag | None:
    """Detect Dart entrypoints.

    Today covers ``@pragma('vm:entry-point')``, the explicit Dart marker
    for functions invoked from native code (FFI callbacks, platform-
    channel handlers, deferred loading targets). Flutter lifecycle
    methods on ``StatefulWidget`` / ``StatelessWidget`` (``build``,
    ``initState``, ``dispose``) are not flagged here because they
    execute in-process and aren't directly attacker-reachable —
    add them via the override file if you want them surfaced.
    """
    if (
        unit.kind == NodeKind.FUNCTION
        and unit.name == "onRequest"
        and "routes" in Path(path).parts
        and unit.parameters
        and unit.parameters[0].type_ref is not None
        and unit.parameters[0].type_ref.name == "RequestContext"
    ):
        return api_tag("Dart Frog request handler")
    decorators = cache.declarations.decorators(unit)
    for line in decorators:
        if _DART_VM_ENTRY_POINT.match(line):
            return EntrypointTag(
                kind=EntrypointKind.API,
                trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
                description="Dart @pragma('vm:entry-point') native callback",
                asset_value=AssetValue.HIGH,
            )
    return None


def _detect_move(
    cache: _SourceCache,
    unit: CodeUnit,
    path: str,
) -> EntrypointTag | None:
    attributes = dict(unit.attributes)
    if unit.kind.value == "function" and (
        attributes.get("move_entry") or attributes.get("move_public")
    ):
        return EntrypointTag(
            kind=EntrypointKind.API,
            trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
            description="Move public/entry function",
            asset_value=AssetValue.HIGH,
        )
    return None


def _detect_tact(unit: CodeUnit) -> EntrypointTag | None:
    if unit.kind == NodeKind.METHOD and dict(unit.attributes).get("tact_getter"):
        return api_tag("Tact contract getter")
    tact_role = _unit_attr(unit, "tact_role") or unit.name
    if unit.kind.value == "method" and tact_role in {"init", "receive", "external", "bounced"}:
        return EntrypointTag(
            kind=EntrypointKind.API,
            trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
            description="Tact contract receiver/initializer",
            asset_value=AssetValue.HIGH,
        )
    return None


def _detect_func(unit: CodeUnit) -> EntrypointTag | None:
    if unit.name in {
        "main",
        "recv_internal",
        "recv_external",
        "run_ticktock",
    } or "func_method_id" in dict(unit.attributes):
        return EntrypointTag(
            kind=EntrypointKind.API,
            trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
            description="Func receiver/getter entrypoint",
            asset_value=AssetValue.HIGH,
        )
    return None


def _detect_sway(
    cache: _SourceCache,
    unit: CodeUnit,
    path: str,
) -> EntrypointTag | None:
    if dict(unit.attributes).get("sway_public") and not dict(unit.attributes).get("sway_abi"):
        return EntrypointTag(
            kind=EntrypointKind.API,
            trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
            description="Sway public function",
            asset_value=AssetValue.HIGH,
        )
    if unit.kind.value == "method" and dict(unit.attributes).get("sway_abi") is True:
        return EntrypointTag(
            kind=EntrypointKind.API,
            trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
            description="Sway ABI method",
            asset_value=AssetValue.HIGH,
        )
    return None


def _detect_rego(unit: CodeUnit) -> EntrypointTag | None:
    if dict(unit.attributes).get("regal_report") and not unit.parameters:
        return api_tag("Regal linter report rule")
    if unit.name in {"allow", "deny", "violation", "warn"} and not unit.parameters:
        return EntrypointTag(
            kind=EntrypointKind.API,
            trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
            description="Rego policy decision rule",
            asset_value=AssetValue.HIGH,
        )
    return None


def _detect_proto(
    cache: _SourceCache,
    unit: CodeUnit,
    path: str,
) -> EntrypointTag | None:
    del cache, path
    if unit.kind.value == "method" and _unit_attr(unit, "schema_role") == "rpc":
        return EntrypointTag(
            kind=EntrypointKind.API,
            trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
            description="Protocol Buffers service RPC",
            asset_value=AssetValue.HIGH,
        )
    return None


def _detect_thrift(
    cache: _SourceCache,
    unit: CodeUnit,
    path: str,
) -> EntrypointTag | None:
    del cache, path
    if unit.kind.value == "method" and _unit_attr(unit, "schema_role") == "service_function":
        return EntrypointTag(
            kind=EntrypointKind.API,
            trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
            description="Thrift service function",
            asset_value=AssetValue.HIGH,
        )
    return None


def _detect_graphql(unit: CodeUnit) -> EntrypointTag | None:
    if unit.kind.value == "method" and _unit_attr(unit, "schema_role") == "root_operation":
        return EntrypointTag(
            kind=EntrypointKind.API,
            trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
            description="GraphQL root operation field",
            asset_value=AssetValue.HIGH,
        )
    return None


def _unit_attr(unit: CodeUnit, key: str) -> str | None:
    for attr_key, attr_value in unit.attributes:
        if attr_key == key and isinstance(attr_value, str):
            return attr_value
    return None


def _detect_objc(unit: CodeUnit) -> EntrypointTag | None:
    """Detect Objective-C entrypoints by AppDelegate selectors.

    AppDelegate protocol selectors are high-value attack surface —
    ``application:openURL:options:`` handles deep-link invocations and
    ``application:didFinishLaunchingWithOptions:`` is the first code
    reached after launch. Their signatures are stable enough that a
    name match is sufficient.
    """
    # Protocol requirements describe selectors without supplying a callable body.
    if dict(unit.attributes).get("executable") is False:
        return None
    if unit.name in {
        "applicationDidFinishLaunching:",
        "applicationWillFinishLaunching:",
        "application:openFiles:",
        "application:openFile:",
        "application:openURLs:",
    }:
        return api_tag("Objective-C NSApplicationDelegate lifecycle method")
    if unit.name in {
        "scene:openURLContexts:",
        "scene:continueUserActivity:",
        "scene:willConnectToSession:options:",
    }:
        return api_tag("Objective-C UISceneDelegate lifecycle method")
    if unit.name in _OBJC_APP_DELEGATE_SELECTORS:
        return EntrypointTag(
            kind=EntrypointKind.API,
            trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
            description="Objective-C UIApplicationDelegate lifecycle method",
            asset_value=AssetValue.HIGH,
        )
    return None


class _SourceCache:
    """Lazily reads and caches source files during a detection pass."""

    def __init__(
        self,
        language: str | None = None,
        prepared: Mapping[str, CDeclarationIndex] | None = None,
    ) -> None:
        self.owners: dict[str, str] = {}
        self.bases: dict[str, list[str]] = {}
        self.ktor: KtorBindings | None = None
        self._haskell: dict[str, tuple[set[str], bool]] = {}
        self._behaviours: dict[str, set[str]] = {}
        self._python_decorators: dict[str, list[DecoratorFact]] = {}
        self.declarations = DeclarationCache(language, prepared)

    def python_decorators(self, path: str) -> list[DecoratorFact]:
        if path not in self._python_decorators:
            self._python_decorators[path] = python_decorators(
                path, root=self.declarations.syntax_root(path)
            )
        return self._python_decorators[path]

    def behaviours(self, path: str) -> set[str]:
        if path not in self._behaviours:
            root = self.declarations.syntax_root(path)
            self._behaviours[path] = (
                {
                    node_text(name)
                    for form in root.named_children
                    if form.type == "behaviour_attribute"
                    if (name := form.child_by_field_name("name")) is not None
                }
                if root
                else set()
            )
        return self._behaviours[path]

    def haskell_handler(self, unit: CodeUnit) -> EntrypointTag | None:
        path = unit.location.file_path
        if path not in self._haskell:
            root = self.declarations.syntax_root(path)
            if root is None:
                return None
            modules = {
                node_text(module).partition(".")[0]
                for imports in root.named_children
                if imports.type == "imports"
                for item in imports.named_children
                if item.type == "import"
                if (module := item.child_by_field_name("module")) is not None
            }
            # Scaffolded Yesod applications re-export the framework from Import.
            handler_module = any(
                header.type == "header"
                and (module := header.child_by_field_name("module")) is not None
                and node_text(module).startswith("Handler.")
                for header in root.named_children
            )
            self._haskell[path] = modules, handler_module and "Import" in modules
        modules, prelude = self._haskell[path]
        result = unit.return_type.name if unit.return_type else ""
        if _YESOD_HANDLER.fullmatch(unit.name) and (
            "Yesod" in modules or (prelude and result.startswith("Handler "))
        ):
            return api_tag("Yesod route handler")
        # Quantified signatures can retain the entire arrow chain.
        if "Servant" in modules and re.match(
            r"(?:Servant\.)?ServerT?\s", result.rsplit("->", 1)[-1].strip()
        ):
            return api_tag("Servant server declaration")
        return None


def _find_repo_root(start: Path) -> Path:
    """Walk up until we find a directory with pyproject.toml, or give up.

    Falls back to ``start`` if nothing is found so the caller still has a
    sensible base path for the override file lookup.
    """
    for candidate in (start, *start.parents):
        if (candidate / "pyproject.toml").exists():
            return candidate
        if (candidate / OVERRIDE_FILE).exists():
            return candidate
    return start


def _detect_main_functions(
    graph: CodeGraph, declarations: DeclarationCache
) -> dict[str, EntrypointTag]:
    """Mark language-specific program startup functions as CLI entrypoints.

    Uses TRUSTED_INTERNAL because the developer explicitly invoked it —
    it's an API boundary but not an external attacker surface by default.
    Users who want a stricter posture can override via the override file.
    """
    result: dict[str, EntrypointTag] = {}
    for unit in selected_mains(graph, declarations):
        result[unit.id] = EntrypointTag(
            kind=EntrypointKind.USER_INPUT,
            trust_level=TrustLevel.TRUSTED_INTERNAL,
            description="C# top-level statements"
            if unit.name == "<top-level>"
            else "CLI main() entrypoint",
            asset_value=AssetValue.LOW,
        )
    return result


def _detect_pyproject_scripts(
    graph: CodeGraph,
    repo_root: Path,
) -> dict[str, EntrypointTag]:
    """Read console and GUI scripts from pyproject.toml and tag each target.

    Entries take the form ``name = "module.path:function"``. We first try the
    matching node ID directly, then fall back to an unambiguous file path suffix
    match for parses rooted below the import root.
    """
    pyproject = repo_root / "pyproject.toml"
    if not pyproject.exists():
        return {}

    try:
        source = pyproject.read_text()
        data = tomllib.loads(source)
    except (OSError, ValueError):
        return {}

    project = data.get("project")
    if not isinstance(project, dict):
        return {}
    scripts = (
        (section, name, value)
        for section in ("gui-scripts", "scripts")
        if isinstance(entries := project.get(section), dict)
        for name, value in entries.items()
    )
    result: dict[str, EntrypointTag] = {}
    for section, script_name, target in scripts:
        if not isinstance(target, str) or ":" not in target:
            continue
        module_path, func_name = target.rsplit(":", 1)
        node_id = _resolve_script_target(graph, module_path, func_name)
        graph.add_entrypoint_evidence(
            EntrypointEvidence(
                node_id,
                "declaration",
                "pyproject_script",
                SourceLocation(str(pyproject), 1, max(1, len(source.splitlines()))),
                symbol=target,
                binding="resolved" if node_id else "unresolved",
                details=(
                    ("script_name", script_name),
                    ("section", section),
                    ("location_precision", "file"),
                ),
                unresolved=() if node_id else ("script_target",),
            )
        )
        if node_id is None:
            continue
        result[node_id] = EntrypointTag(
            kind=EntrypointKind.USER_INPUT,
            trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
            description=f"pyproject.toml [project.{section}] entry ({target})",
            asset_value=AssetValue.MEDIUM,
        )
    return result


def _resolve_script_target(
    graph: CodeGraph,
    module_path: str,
    func_name: str,
) -> str | None:
    """Find the node id matching a ``module.path:function`` script target."""

    def matches_function(unit: CodeUnit) -> bool:
        return (
            unit.name == func_name
            and unit.kind == NodeKind.FUNCTION
            and lower_suffix(unit.location.file_path) == ".py"
            and unit.id.endswith(f":{func_name}")
        )

    exact_id = f"{module_path}:{func_name}"
    unit = graph.nodes.get(exact_id)
    if unit is not None and matches_function(unit):
        return exact_id

    module = module_path.replace(".", "/")
    suffixes = (f"{module}.py", f"{module}/__init__.py")
    matches: list[str] = []
    for node_id, unit in graph.nodes.items():
        if not matches_function(unit):
            continue
        path = unit.location.file_path.replace("\\", "/")
        if any(path == suffix or path.endswith(f"/{suffix}") for suffix in suffixes):
            matches.append(node_id)
    if len(matches) == 1:
        return matches[0]
    return None


def _load_override_file(
    graph: CodeGraph,
    repo_root: Path,
) -> dict[str, EntrypointTag]:
    """Parse ``.trailmark/entrypoints.toml`` into EntrypointTag entries.

    An entry may identify a single node by id or reference, OR declare a
    rule that matches many nodes at once. Rule-based entries accept any
    combination of:

    - ``file_glob``: match slash-bounded source path suffixes within the
      configuration root against a shell glob supporting ``**`` (recursive)
      and ``*`` (single-segment).
    - ``param_type``: match functions whose parameter list includes a
      declared type with this name (exact ``TypeRef.name`` match).
    - ``name_regex``: match functions whose ``name`` satisfies the regex.

    When multiple conditions are supplied in one entry they are combined
    with AND. Later entries in the file override earlier ones when two
    rules would tag the same node.

    Examples:

        # Single-node (unchanged)
        [[entrypoint]]
        node = "cli:main"
        kind = "api"

        # All PHP scripts under public_html/
        [[entrypoint]]
        file_glob = "public_html/**/*.php"
        kind = "user_input"
        trust = "untrusted_external"
        asset_value = "high"

        # Any function that takes a PSR-7 request
        [[entrypoint]]
        param_type = "ServerRequestInterface"
        kind = "api"
        trust = "untrusted_external"

        # Functions whose name starts with `handle_`
        [[entrypoint]]
        name_regex = "^handle_"
        kind = "api"
    """
    path = repo_root / OVERRIDE_FILE
    if not path.exists():
        return {}

    try:
        source = path.read_text()
        data = tomllib.loads(source)
    except (OSError, ValueError):
        return {}

    entries = data.get("entrypoint")
    if not isinstance(entries, list):
        return {}

    result: dict[str, EntrypointTag] = {}
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        for node_id, tag in _entry_to_matches(graph, entry, repo_root):
            result[node_id] = tag
            graph.add_entrypoint_evidence(
                EntrypointEvidence(
                    node_id,
                    "override",
                    "entrypoint_override",
                    SourceLocation(str(path), 1, max(1, len(source.splitlines()))),
                    symbol=entry.get("node"),
                    details=(("entry_index", index), ("location_precision", "file")),
                )
            )
    return result


def _entry_to_matches(
    graph: CodeGraph,
    entry: dict[str, Any],
    repo_root: Path,
) -> list[tuple[str, EntrypointTag]]:
    """Produce every (node_id, tag) pair an override-file entry implies.

    Returns an empty list if the entry is malformed, references an
    unknown node, or matches nothing.
    """
    # A mistyped condition must not silently broaden a multi-condition rule.
    for field in ("node", "file_glob", "param_type", "name_regex", "description"):
        if field in entry and not isinstance(entry[field], str):
            return []
    tag = _entry_tag(entry)
    if tag is None:
        return []

    node_ref = entry.get("node")
    if isinstance(node_ref, str):
        node_id = _resolve_override_node(graph, node_ref)
        if node_id is None:
            logging.getLogger(__name__).warning("Entrypoint override matches no node: %s", node_ref)
            return []
        return [(node_id, tag)]

    # Rule-based entry — compile match conditions.
    conditions = _compile_rule_conditions(entry, repo_root)
    if conditions is None:
        # No recognized rule fields (and no `node`); nothing to do.
        return []

    matches: list[tuple[str, EntrypointTag]] = []
    for node_id, unit in graph.nodes.items():
        if unit.kind not in {NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.PROCEDURE}:
            continue
        if all(condition(unit) for condition in conditions):
            matches.append((node_id, tag))
    return matches


def _entry_tag(entry: dict[str, Any]) -> EntrypointTag | None:
    """Build the EntrypointTag shared across every match of an entry."""
    kind_name = entry.get("kind", "user_input")
    trust_name = entry.get("trust", "untrusted_external")
    asset_name = entry.get("asset_value", "medium")
    description = entry.get("description")

    if not all(isinstance(value, str) for value in (kind_name, trust_name, asset_name)):
        return None
    kind = _KIND_BY_NAME.get(kind_name)
    trust = _TRUST_BY_NAME.get(trust_name)
    asset = _ASSET_BY_NAME.get(asset_name)
    if kind is None or trust is None or asset is None:
        return None

    return EntrypointTag(
        kind=kind,
        trust_level=trust,
        description=description if isinstance(description, str) else None,
        asset_value=asset,
    )


def _compile_rule_conditions(
    entry: dict[str, Any],
    repo_root: Path,
) -> list[Any] | None:
    """Translate rule fields into predicates evaluated per CodeUnit.

    Returns None if the entry contains no recognized rule fields.
    """
    conditions: list[Any] = []
    file_glob = entry.get("file_glob")
    if isinstance(file_glob, str):
        pattern = _glob_to_regex(file_glob)
        conditions.append(
            lambda unit, p=pattern: _matches_file_glob(unit.location.file_path, p, repo_root),
        )

    param_type = entry.get("param_type")
    if isinstance(param_type, str):
        conditions.append(
            lambda unit, t=param_type: any(
                p.type_ref is not None and p.type_ref.name == t for p in unit.parameters
            ),
        )

    name_regex = entry.get("name_regex")
    if isinstance(name_regex, str):
        try:
            pattern = re.compile(name_regex)
        except re.error:
            return None
        conditions.append(
            lambda unit, p=pattern: bool(p.search(unit.name)),
        )

    return conditions or None


def _matches_file_glob(path: str, pattern: re.Pattern[str], repo_root: Path) -> bool:
    """Match suffixes within the root, independent of checkout parent names."""
    if not path:
        return False
    source_path = Path(path.replace("\\", "/"))
    root = repo_root.resolve()
    if not source_path.is_absolute():
        cwd_path = source_path.resolve()
        source_path = cwd_path if cwd_path.is_relative_to(root) else root / source_path
    try:
        relative = source_path.resolve().relative_to(root).as_posix()
    except ValueError:
        return False
    return pattern.search(relative) is not None


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    return compile_path_glob(pattern, suffix=True)


def _resolve_override_node(graph: CodeGraph, reference: str) -> str | None:
    """Resolve an override reference to a concrete node id.

    Accepts either a literal node id (``cli:main``) or a Python-style
    ``module.path:function`` reference, which we resolve the same way
    pyproject.toml scripts are resolved.
    """
    if reference in graph.nodes:
        return reference
    scoped = [node_id for node_id in graph.nodes if node_id.endswith("::" + reference)]
    if len(scoped) == 1:
        return scoped[0]
    if ":" in reference:
        module_path, func_name = reference.rsplit(":", 1)
        return _resolve_script_target(graph, module_path, func_name)
    return None


_SOURCE_DETECTORS = {
    extension: detector
    for extensions, detector in (
        ((".py",), _detect_python),
        ((".rs",), _detect_rust),
        ((".sol",), _detect_solidity),
        ((".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"), _detect_js_ts),
        ((".php", ".phtml"), _detect_php),
        ((".cairo",), _detect_cairo),
        ((".circom",), _detect_circom),
        ((".masm",), _detect_masm),
        ((".hs",), _detect_haskell),
        ((".erl",), _detect_erlang),
        ((".swift",), _detect_swift),
        ((".dart",), _detect_dart),
        ((".move",), _detect_move),
        ((".sw",), _detect_sway),
        ((".proto",), _detect_proto),
        ((".thrift",), _detect_thrift),
        ((".rb",), _detect_ruby),
        ((".c", ".cpp", ".cc", ".cxx", ".h", ".hpp", ".hh", ".hxx"), _detect_c_cpp),
    )
    for extension in extensions
}
_UNIT_DETECTORS = {
    ".m": _detect_objc,
    ".mm": _detect_objc,
    ".tact": _detect_tact,
    ".fc": _detect_func,
    ".func": _detect_func,
    ".rego": _detect_rego,
    ".graphql": _detect_graphql,
    ".gql": _detect_graphql,
    ".graphqls": _detect_graphql,
}
