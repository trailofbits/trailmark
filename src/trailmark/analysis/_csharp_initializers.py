"""Source-backed candidates for C# module initialization."""

from collections import defaultdict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from tree_sitter import Node

from trailmark._paths import lower_suffix
from trailmark.analysis._entrypoint_declarations import DeclarationCache
from trailmark.analysis._startup import _csharp_programs
from trailmark.models.entrypoints import EntrypointEvidence
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, NodeKind
from trailmark.parsers._common import make_location, node_text

_NAMESPACE = "System.Runtime.CompilerServices"
_SHORT = {"ModuleInitializer", "ModuleInitializerAttribute"}
_QUALIFIED = {f"{_NAMESPACE}.{name}" for name in _SHORT}
_ATTRIBUTE = f"{_NAMESPACE}.ModuleInitializerAttribute"
_CONTAINERS = {"class_declaration", "struct_declaration", "interface_declaration"}


def _modifiers(node: Node) -> set[str]:
    return {node_text(c) for c in node.named_children if c.type == "modifier"}


def _accessible(member: Node) -> bool:
    """Every enclosing type contributes to the method's effective accessibility."""
    while True:
        if any(c.type == "type_parameter_list" for c in member.named_children):
            return False
        modifiers = _modifiers(member)
        if "private" in modifiers or ("protected" in modifiers and "internal" not in modifiers):
            return False
        parent = member.parent.parent if member.parent else None
        if parent is None or parent.type not in _CONTAINERS:
            return member.type in _CONTAINERS
        if parent.type != "interface_declaration" and not modifiers & {"internal", "public"}:
            return False
        member = parent


def _attributes(method: Node) -> Iterator[Node]:
    if method.type != "method_declaration" or method.has_error:
        return
    groups = [c for c in method.named_children if c.type == "attribute_list"]
    if not groups:
        return
    returns = method.child_by_field_name("returns")
    parameters = method.child_by_field_name("parameters")
    modifiers = _modifiers(method)
    if (
        returns is None
        or node_text(returns) != "void"
        or parameters is None
        or any(p.type != "comment" for p in parameters.named_children)
        or method.child_by_field_name("body") is None
        or "static" not in modifiers
        or modifiers & {"virtual", "abstract"}
        or not _accessible(method)
    ):
        return
    for group in groups:
        if any(
            c.type == "attribute_target_specifier"
            and not any(t.type == "method" for t in c.children)
            for c in group.named_children
        ):
            continue
        for marker in group.named_children:
            if marker.type != "attribute":
                continue
            if not any(
                c.type == "attribute_argument_list"
                and any(a.type != "comment" for a in c.named_children)
                for c in marker.named_children
            ):
                yield marker


def _parents(path: str) -> Iterator[str]:
    while path:
        yield path
        path = path.rpartition(".")[0]


def _scopes(owner: str, bases: Mapping[str, list[str]]) -> set[str]:
    """An accessible nested attribute type can also come from a base class."""
    result = {"", *_parents(owner.partition(":")[2])}
    pending = [owner]
    seen = set()
    while pending:
        parent = pending.pop()
        if parent in seen:
            continue
        seen.add(parent)
        result.add(parent.partition(":")[2])
        pending.extend(bases.get(parent, ()))
    return result


def _spelling(node: Node) -> str:
    return "".join(node_text(node).split())


def _relative(name: str, namespace: str, symbols: set[str]) -> str:
    """Resolve a using inside its namespace before trying the global namespace."""
    if name.startswith("global::"):
        return name.removeprefix("global::")
    head = name.partition(".")[0]
    for prefix in _parents(namespace):
        if f"{prefix}.{head}" in symbols:
            return f"{prefix}.{name}"
    return name


@dataclass
class _Usings:
    namespaces: set[str] = field(default_factory=set)
    aliases: dict[str, str | None] = field(default_factory=dict)
    static: set[str] = field(default_factory=set)

    def collect(
        self, body: Node, symbols: set[str], *, globally: bool, namespace: str = ""
    ) -> None:
        for item in body.named_children:
            if item.type == "file_scoped_namespace_declaration" and (
                ident := item.child_by_field_name("name")
            ):
                namespace = _spelling(ident)
            if item.type != "using_directive" or item.has_error:
                continue
            words = {c.type for c in item.children}
            if ("global" in words) != globally:
                continue
            name = item.child_by_field_name("name")
            target = next(
                (n for n in item.named_children if n != name and n.type != "comment"), None
            )
            if not target:
                continue
            path = _relative(_spelling(target), namespace, symbols)
            if "static" in words:
                self.static.add(path)
            elif name is None:
                self.namespaces.add(path)
            else:
                alias = node_text(name)
                if self.aliases.setdefault(alias, path) != path:
                    self.aliases[alias] = None

    def local(self, method: Node, symbols: set[str]) -> "_Usings":
        result = _Usings(self.namespaces.copy(), self.aliases.copy(), self.static.copy())
        scopes = []
        scope = method.parent
        while scope is not None:
            if scope.type in {"compilation_unit", "namespace_declaration"}:
                scopes.append(scope)
            scope = scope.parent
        namespace = ""
        for scope in reversed(scopes):
            if ident := scope.child_by_field_name("name"):
                namespace = f"{namespace}.{_spelling(ident)}".lstrip(".")
            body = scope.child_by_field_name("body") or scope
            result.collect(body, symbols, globally=False, namespace=namespace)
        return result


def _canonical(name: str, symbols: set[str]) -> bool:
    # A competing unsuffixed class makes the abbreviated attribute ambiguous.
    return name == _ATTRIBUTE or (name in _QUALIFIED and name not in symbols)


def _competes(names: set[str], scopes: set[str], symbols: set[str]) -> bool:
    for prefix in scopes:
        for name in names:
            path = f"{prefix}.{name}".lstrip(".")
            if path in symbols and path != _ATTRIBUTE:
                return True
    return False


def _matches(marker: Node, scopes: set[str], imports: _Usings, symbols: set[str]) -> bool:
    identifier = marker.child_by_field_name("name")
    if identifier is None:
        return False
    spelling = _spelling(identifier)
    # A verbatim final identifier disables the optional Attribute suffix.
    verbatim = spelling.replace("::", ".").rpartition(".")[2].startswith("@")
    name = spelling.replace("@", "")
    if verbatim and name.endswith("ModuleInitializer") and name not in imports.aliases:
        return False
    if name.startswith("global::"):
        return _canonical(name.removeprefix("global::"), symbols)
    head, sep, rest = name.replace("::", ".").partition(".")
    if head in imports.aliases:
        names = {head} if sep or verbatim else {head, head + "Attribute"}
        if "::" not in name and _competes(names, scopes, symbols):
            return False
        target = imports.aliases[head]
        if not sep:
            return target == _ATTRIBUTE
        return target is not None and _canonical(f"{target}.{rest}", symbols)
    if name in _QUALIFIED:
        return _canonical(name, symbols) and not any(
            f"{prefix}.System" in symbols for prefix in scopes if prefix
        )
    if name not in _SHORT:
        return False
    if name == "ModuleInitializer" and "ModuleInitializerAttribute" in imports.aliases:
        return imports.aliases["ModuleInitializerAttribute"] == _ATTRIBUTE
    # An unqualified attribute can bind a source type with either spelling.
    prefixes = scopes | imports.namespaces
    if _NAMESPACE not in prefixes:
        return False
    names = {name} if verbatim else {name, name + "Attribute"}
    return not _competes(names, prefixes | imports.static, symbols)


def record_csharp_initializers(
    graph: CodeGraph,
    declarations: DeclarationCache,
    owners: Mapping[str, str],
    bases: Mapping[str, list[str]],
) -> None:
    """Retain declaration evidence without inferring a call from Main."""
    paths: set[str] = set()
    methods: list[tuple[CodeUnit, Node, list[Node]]] = []
    for unit in graph.nodes.values():
        path = unit.location.file_path
        if lower_suffix(path) != ".cs":
            continue
        paths.add(path)
        if unit.kind != NodeKind.METHOD or not dict(unit.attributes).get("csharp_static"):
            continue
        method = declarations.declaration(unit)
        if (
            method
            and make_location(method, path) == unit.location
            and (name := method.child_by_field_name("name"))
            and node_text(name) == unit.name
            and (markers := list(_attributes(method)))
        ):
            methods.append((unit, method, markers))
    if not methods:
        return
    programs = _csharp_programs(graph, paths)
    imports: dict[Path, _Usings] = defaultdict(_Usings)
    symbols: dict[Path, set[str]] = defaultdict(set)
    for unit in graph.nodes.values():
        if unit.kind in {
            NodeKind.CLASS,
            NodeKind.STRUCT,
            NodeKind.INTERFACE,
            NodeKind.ENUM,
            NodeKind.NAMESPACE,
        } and (group := programs.get(unit.location.file_path)):
            symbols[group].update(_parents(unit.id.partition(":")[2]))
    for path, program in programs.items():
        if root := declarations.syntax_root(path):
            imports[program].collect(root, symbols[program], globally=True)
    contexts: dict[Node, _Usings] = {}
    for unit, method, markers in methods:
        owner = owners.get(unit.id)
        if not owner:
            continue
        path = unit.location.file_path
        program = programs[path]
        # Reuse directive lookup when many attributed methods share a namespace.
        scope = method
        while scope.parent and scope.type not in {"namespace_declaration", "compilation_unit"}:
            scope = scope.parent
        if scope not in contexts:
            contexts[scope] = imports[program].local(method, symbols[program])
        visible = contexts[scope]
        scopes = _scopes(owner, bases)
        sites = [
            marker for marker in markers if _matches(marker, scopes, visible, symbols[program])
        ]
        if len(sites) == 1:
            graph.add_entrypoint_evidence(
                EntrypointEvidence(
                    unit.id,
                    "language",
                    "csharp.module_initializer",
                    make_location(sites[0], path),
                    source_id=owner,
                    symbol=unit.name,
                    unresolved=(
                        "attribute_binding",
                        "project_membership",
                        "conditional_compilation",
                        "runtime_activation",
                    ),
                )
            )
