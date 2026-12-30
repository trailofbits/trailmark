"""Link simple type-qualified calls using the declaring package and explicit imports."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
from dataclasses import replace

from tree_sitter import Node

from trailmark.models.edges import EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import TYPE_KINDS, CodeUnit, NodeKind, SourceLocation
from trailmark.parsers._binding_index import scope_index, syntax_nodes
from trailmark.parsers._common import first_child_by_type, make_location, node_text
from trailmark.parsers._java_inheritance import JavaInheritance


def explicit_imports(root: Node, *, wildcards: set[str] | None = None) -> dict[str, str | None]:
    """Keep a conflicting explicit import from falling back to the current package."""
    imports: dict[str, str | None] = {}
    headers = first_child_by_type(root, "import_list") or root
    for header in headers.named_children:
        if header.type not in {"import_declaration", "import_header"}:
            continue
        path = next(
            (c for c in header.named_children if c.type in {"identifier", "scoped_identifier"}),
            None,
        )
        if path is None:
            continue
        target = node_text(path)
        if any(c.type in {"asterisk", "wildcard_import"} for c in header.children):
            if wildcards is not None:
                wildcards.add(target)
            continue
        alias = first_child_by_type(header, "import_alias")
        name = node_text(alias.named_children[-1]) if alias else target.rsplit(".", 1)[-1]
        if imports.setdefault(name, target) != target or any(
            c.type == "static" for c in header.children
        ):
            imports[name] = None
    return imports


_SCOPES = frozenset(
    {
        "class_body",
        "interface_body",
        "enum_body",
        "enum_class_body",
        "method_declaration",
        "constructor_declaration",
        "record_declaration",
        "compact_constructor_declaration",
        "function_declaration",
        "block",
        "lambda_expression",
        "lambda_literal",
        "statements",
        "catch_clause",
        "try_with_resources_statement",
        "for_statement",
        "source_file",
    }
)
_BINDINGS = (
    ("variable_declarator", "name"),
    ("formal_parameter", "name"),
    ("catch_formal_parameter", "name"),
    ("enum_constant", "name"),
    ("instanceof_expression", "name"),
    ("resource", "name"),
    ("variable_declaration", "name"),
    ("class_declaration", "name"),
    ("interface_declaration", "name"),
    ("enum_declaration", "name"),
    ("record_declaration", "name"),
)


_SPECIAL_BINDINGS = frozenset(
    {
        "lambda_expression",
        "class_parameter",
        "object_declaration",
        "class_declaration",
        "interface_declaration",
        "enum_declaration",
        "record_declaration",
        "enhanced_for_statement",
        "catch_block",
        "type_pattern",
        "variable_declaration",
        "variable_declarator",
    }
)


def _special_scope(node: Node) -> tuple[Node | None, Node | None]:
    """Some bindings have no name field or take effect only inside a specific body."""
    parent = node.parent
    if node.type == "lambda_expression":
        return node.child_by_field_name("parameters"), node
    if node.type == "enhanced_for_statement":
        return node.child_by_field_name("name"), node.child_by_field_name("body")
    if node.type == "catch_block":
        return first_child_by_type(node, "simple_identifier"), node
    if node.type == "type_pattern":
        while parent is not None and parent.type not in {
            "switch_rule",
            "switch_block_statement_group",
        }:
            parent = parent.parent
        return first_child_by_type(node, "identifier"), parent
    if parent is None:
        return None, None
    if node.type == "class_parameter":
        return first_child_by_type(node, "simple_identifier"), parent.parent
    if node.type in {"class_declaration", "object_declaration"} and parent.type in {
        "class_body",
        "statements",
    }:
        return first_child_by_type(node, "type_identifier"), parent
    if parent.type == "constant_declaration":
        return node.child_by_field_name("name"), parent.parent
    if (
        parent.type == "property_declaration"
        and parent.parent is not None
        and parent.parent.type == "source_file"
    ):
        return first_child_by_type(node, "simple_identifier"), parent.parent
    return None, None


def _member_binding(node: Node) -> tuple[Node | None, Node | None]:
    """Find the type that declares an inheritable field, property or nested type."""
    parent = node.parent
    if parent is None:
        return None, None
    if node.type == "class_parameter" and first_child_by_type(node, "binding_pattern_kind") is None:
        return None, None  # A plain Kotlin constructor parameter isn't inherited.
    declaration = parent if node.type in {"variable_declarator", "variable_declaration"} else node
    body = declaration.parent
    if body is not None and body.type == "enum_body_declarations":
        body = body.parent
    if body is None or body.type not in {
        "class_body",
        "interface_body",
        "enum_body",
        "enum_class_body",
        "primary_constructor",
    }:
        return None, None
    modifiers = first_child_by_type(declaration, "modifiers")
    if modifiers and any(node_text(c) == "private" for c in modifiers.children):
        return None, None  # Lexical scope already covers the declaring class.
    name = node.child_by_field_name("name")
    if node.type in {"class_parameter", "variable_declaration"}:
        name = first_child_by_type(node, "simple_identifier")
    return name, body.parent


def _extra_bindings(
    root: Node, path: str, members: dict[str, set[SourceLocation]]
) -> dict[str, set[int]]:
    names: dict[str, set[int]] = defaultdict(set)
    for node in syntax_nodes(root, _SPECIAL_BINDINGS):
        member, owner = _member_binding(node)
        if member is not None and owner is not None:
            members[node_text(member)].add(make_location(owner, path))
        name, owner = _special_scope(node)
        if name is not None and owner is not None and name.named_child_count == 0:
            names[node_text(name)].add(owner.id)
    return names


def _shadowed(receiver: Node, name: str, extra: dict[str, set[int]]) -> bool:
    if scope_index(receiver, _SCOPES, _BINDINGS).declaration(receiver, name, True):
        return True
    if name in extra:
        owner = receiver.parent
        while owner is not None:
            if owner.id in extra[name]:
                return True
            owner = owner.parent
    return False


def java_modifiers(node: Node) -> set[str]:
    """Read Java keywords as tokens or named visibility and modifier nodes."""
    return {
        node_text(flag)
        for child in node.named_children
        if child.type == "modifiers"
        for flag in child.children
        if not flag.is_named or flag.type in {"visibility", "modifier"}
    }


def java_bases(node: Node) -> Iterator[tuple[EdgeKind, str]]:
    """Yield each written base name before any graph-wide name inference."""
    for clause in node.named_children:
        if clause.type not in {"superclass", "super_interfaces", "extends_interfaces"}:
            continue
        kind = EdgeKind.IMPLEMENTS if clause.type == "super_interfaces" else EdgeKind.INHERITS
        for name in _base_names(clause):
            yield kind, name


def _base_names(node: Node) -> list[str]:
    """Read type names without constructor arguments or generic type arguments."""
    if node.type == "delegation_specifier":
        spec = first_child_by_type(node, "constructor_invocation") or first_child_by_type(
            node, "explicit_delegation"
        )
        base = first_child_by_type(spec or node, "user_type")
        if base is None:
            return []
        return [".".join(node_text(c) for c in base.named_children if c.type == "type_identifier")]
    types = first_child_by_type(node, "type_list") or node
    return [
        node_text(c).partition("<")[0].strip()
        for c in types.named_children
        if c.type in {"type_identifier", "scoped_type_identifier", "generic_type"}
    ]


def _qualified(name: str, package: str, imports: dict[str, str | None]) -> str | None:
    if "." in name:
        return name
    return imports.get(name, f"{package}.{name}" if package else name)


class QualifiedCalls:
    """Retain source facts only until the complete set of types is available."""

    def __init__(self) -> None:
        self.packages: dict[str, str] = {}
        self.calls: dict[SourceLocation, tuple[str, str, int]] = {}
        self.members: dict[str, set[SourceLocation]] = defaultdict(set)
        self.base_names: dict[SourceLocation, set[str]] = defaultdict(set)
        self.java_types = JavaInheritance()

    def collect(self, graph: CodeGraph, root: Node, package: str) -> None:
        self.packages[graph.root_path] = package
        if root.has_error:
            return
        wildcards: set[str] = set()
        imports = explicit_imports(root, wildcards=wildcards)
        if graph.language == "java":
            self.java_types.collect(root, graph.root_path, imports, wildcards)
        extra = _extra_bindings(root, graph.root_path, self.members)
        # Kotlin delegation clauses and some Java generic or interface bases
        # have no resolved graph edge. Keep their names for shadow checks only.
        clauses = frozenset(
            {"delegation_specifier", "superclass", "super_interfaces", "extends_interfaces"}
        )
        for clause in syntax_nodes(root, clauses):
            if clause.parent is None:
                continue
            for name in _base_names(clause):
                base = _qualified(name, package, imports)
                if base:
                    self.base_names[make_location(clause.parent, graph.root_path)].add(base)
        for site in graph.call_sites.values():
            if site.receiver is None or site.gaps:
                continue
            name = site.receiver.expression
            if not name.replace("$", "_").isidentifier():
                continue
            qualified = _qualified(name, package, imports)
            if not qualified:
                continue
            span = site.receiver.location
            receiver = root.named_descendant_for_point_range(
                (span.start_line - 1, span.start_col or 0), (span.end_line - 1, span.end_col or 0)
            )
            if receiver is None or receiver.type not in {"simple_identifier", "identifier"}:
                continue
            if _shadowed(receiver, name, extra):
                continue
            self.calls[site.location] = (name, qualified, len(site.arguments))

    def link(self, graph: CodeGraph) -> None:
        """Resolve a single fixed-arity declaration, never a name-only match."""
        self.java_types.link(graph, self.packages)
        if not self.calls:
            return
        owners: dict[str, str] = {}
        bases: set[str] = set()
        parents: dict[str, list[str]] = defaultdict(list)
        for edge in graph.edges:
            if edge.kind == EdgeKind.CONTAINS:
                owners[edge.target_id] = edge.source_id
            elif edge.kind in {EdgeKind.INHERITS, EdgeKind.IMPLEMENTS}:
                parents[edge.source_id].append(edge.target_id)
                if edge.kind == EdgeKind.INHERITS:
                    bases.add(edge.source_id)
        types: dict[str, list[CodeUnit]] = defaultdict(list)
        methods: dict[tuple[str, str], list[CodeUnit]] = defaultdict(list)
        companions: dict[str, list[CodeUnit]] = defaultdict(list)
        for unit in graph.nodes.values():
            owner = graph.nodes.get(owners.get(unit.id, ""))
            if owner is None:
                continue
            if unit.kind == NodeKind.METHOD:
                methods[owner.id, unit.name].append(unit)
            elif unit.kind in TYPE_KINDS and owner.kind == NodeKind.MODULE:
                package = self.packages[unit.location.file_path]
                types[f"{package}.{unit.name}" if package else unit.name].append(unit)
            elif dict(unit.attributes).get("kotlin_object") == "companion_object":
                companions[owner.id].append(unit)
        for unit in graph.nodes.values():
            if unit.kind in TYPE_KINDS:
                for base in self.base_names.get(unit.location, ()):
                    parents[unit.id].extend(candidate.id for candidate in types.get(base, ()))
        for index, edge in enumerate(graph.edges):
            if edge.kind != EdgeKind.CALLS or edge.location not in self.calls:
                continue
            if edge.target_id in graph.nodes or edge.confidence != EdgeConfidence.INFERRED:
                continue
            receiver, qualified, count = self.calls[edge.location]
            candidates = types.get(qualified, [])
            if len(candidates) != 1:
                continue
            owner = candidates[0]
            members = self.members.get(receiver)
            if members and _member_in_scope(graph, edge.source_id, members, owners, parents):
                continue
            same_package = (
                self.packages[edge.location.file_path] == self.packages[owner.location.file_path]
            )
            if owner.id in bases or not _visible(owner, same_package):
                continue
            if graph.language == "kotlin":
                if dict(edge.attributes).get("argument_count") != count:
                    continue
                if not dict(owner.attributes).get("kotlin_object"):
                    if len(companions[owner.id]) != 1:
                        continue
                    owner = companions[owner.id][0]
                if not _visible(owner, same_package) or dict(owner.attributes).get(
                    "incomplete_overload_scope"
                ):
                    continue
            name = edge.target_id.rsplit(".", 1)[-1]
            target = _fixed_method(graph, methods.get((owner.id, name), []), count)
            if target is not None and _visible(target, same_package):
                graph.edges[index] = replace(edge, target_id=target.id)


def _member_in_scope(
    graph: CodeGraph,
    source: str,
    members: set[SourceLocation],
    owners: dict[str, str],
    parents: dict[str, list[str]],
) -> bool:
    """An enclosing or inherited member can hide the imported receiver name."""
    pending = {source}
    while source in owners and owners[source] not in pending:
        source = owners[source]
        pending.add(source)
    visited: set[str] = set()
    while pending:
        current = pending.pop()
        if current in visited or current not in graph.nodes:
            continue
        visited.add(current)
        if graph.nodes[current].location in members:
            return True
        pending.update(parents.get(current, ()))
    return False


def _visible(unit: CodeUnit, same_package: bool) -> bool:
    attrs = dict(unit.attributes)
    if attrs.get("java_private") or attrs.get("kotlin_visibility") in {"private", "protected"}:
        return False
    return same_package or not (attrs.get("java_package_private") or attrs.get("java_protected"))


def _fixed_method(graph: CodeGraph, methods: list[CodeUnit], count: int) -> CodeUnit | None:
    match = None
    for method in methods:
        attrs = dict(method.attributes)
        if graph.language == "java":
            if method.id not in graph.parameter_bindings:
                return None
            arity = len(method.parameters)
        else:
            arity = attrs.get("positional_arity")
            if arity is None:
                return None
        if arity == count:
            if match is not None or graph.language == "java" and not attrs.get("java_static"):
                return None
            match = method
    return match
