"""VB.NET declarations, overloads and conservative method binding."""

from __future__ import annotations

import logging
import re
from collections import Counter, defaultdict
from dataclasses import replace
from pathlib import Path

from tree_sitter import Language, Node, Parser

from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import BranchInfo, CodeUnit, NodeKind, Parameter, TypeRef
from trailmark.parsers._common import (
    add_contains_edge,
    add_module_node,
    make_location,
    module_id_from_path,
    node_text,
    parse_directory,
)
from trailmark.parsers._evidence import collect_source_evidence
from trailmark.parsers._simple import first_child_type
from trailmark.parsers._walk import walk_owned
from trailmark.parsers.vb._nested import NestedTypes
from trailmark.tree_sitter_custom._native import bundled_language

_LOG = logging.getLogger(__name__)
_TYPES = {
    "namespace_block": NodeKind.NAMESPACE,
    "module_block": NodeKind.CLASS,
    "class_block": NodeKind.CLASS,
    "structure_block": NodeKind.STRUCT,
    "interface_block": NodeKind.INTERFACE,
    "enum_block": NodeKind.ENUM,
}
_BRANCHES = {
    "if_statement",
    "elseif_clause",
    "for_statement",
    "for_each_statement",
    "while_statement",
    "do_statement",
    "case_clause",
    "catch_block",
    "conditional_expression",
}


def _name(node: Node) -> str:
    return node_text(node).strip("[]")


def _recovery_barriers(root: Node) -> tuple[set[str], set[int]]:
    """Names hidden by damaged syntax and rows within conditional compilation."""
    names: set[str] = set()
    pending = [root]
    while pending:
        node = pending.pop()
        if node.is_error or node.is_missing:
            damaged = node.parent if node.is_missing and node.parent is not None else node
            names.update(re.findall(r"\w+", node_text(damaged).casefold()))
        else:
            pending.extend(child for child in node.children if child.has_error)

    rows = set()
    depth = 0
    for row, line in enumerate((root.text or b"").split(b"\n"), root.start_point.row):
        directive = re.match(rb"\s*#\s*(If|End\s+If)\b", line, re.I)
        if directive is not None:
            depth += 1 if directive[1].lower() == b"if" else -1
        if depth:
            rows.add(row)
    return names, rows


def _parameters(node: Node) -> tuple[Parameter, ...]:
    parameters = node.child_by_field_name("parameters")
    items = parameters.named_children if parameters is not None else node.named_children
    result = []
    for item in items:
        if item.type not in {"parameter", "lambda_parameter"}:
            continue
        name = item.child_by_field_name("name")
        clause = first_child_type(item, {"as_clause"})
        annotation = clause.child_by_field_name("type") if clause is not None else None
        default = item.child_by_field_name("default_value")
        if name is not None:
            result.append(
                Parameter(
                    _name(name),
                    TypeRef(
                        node_text(annotation)
                        + "".join(
                            node_text(rank)
                            for rank in item.named_children
                            if rank.type == "array_rank_specifier"
                        )
                    )
                    if annotation
                    else None,
                    node_text(default) if default else None,
                )
            )
    return tuple(result)


class VisualBasicParser:
    """Parse VB.NET source; no VB6/VBA, compiler binding or generated code."""

    @property
    def language(self) -> str:
        return "vb"

    def __init__(self) -> None:
        self._parser = Parser(Language(bundled_language("vb")))

    def parse_directory(self, dir_path: str) -> CodeGraph:
        nested = NestedTypes()

        def link(graph: CodeGraph) -> None:
            nested.link(graph)
            _bind_constructions(graph, nested)

        return parse_directory(
            lambda path: self._parse_file(path, nested), "vb", dir_path, (".vb",), link_calls=link
        )

    def parse_file(self, file_path: str) -> CodeGraph:
        nested = NestedTypes()
        graph = self._parse_file(file_path, nested)
        nested.link(graph)
        return graph

    def _parse_file(self, file_path: str, nested: NestedTypes) -> CodeGraph:
        root = self._parser.parse(Path(file_path).read_bytes()).root_node
        module = module_id_from_path(file_path)
        if root.has_error:
            _LOG.warning("VB.NET syntax errors in %s; graph may be incomplete", file_path)
            nested.damaged.add(module)
        graph = CodeGraph(language=self.language, root_path=file_path)
        add_module_node(root, file_path, module, graph)
        declarations: list[tuple[Node, str, str, Node | None]] = []
        member_shadows: dict[str, set[str]] = defaultdict(set)
        methods: dict[tuple[str, str], list[str]] = defaultdict(list)
        containers: dict[str, set[str]] = defaultdict(set)
        calls: list[tuple[str, str, Node, Node, set[str], bool]] = []
        constructions: list[tuple[str, Node, Node]] = []
        import_aliases: set[str] = set()

        def child_id(owner: str, name: str) -> str:
            return f"{owner}:{name}" if owner == module else f"{owner}.{name}"

        def collect(node: Node, owner: str) -> None:
            if node.type in _TYPES:
                name_node = node.child_by_field_name("name")
                if name_node is None:
                    return
                name = _name(name_node)
                ident = child_id(owner, name)
                if ident in graph.nodes:
                    ident += f"@{node.start_byte}"
                graph.nodes[ident] = CodeUnit(
                    id=ident,
                    name=name,
                    kind=_TYPES[node.type],
                    location=make_location(node, file_path),
                    attributes=(("vb_module", node.type == "module_block"),),
                )
                add_contains_edge(graph, owner, ident)
                nested.declare(node, ident, owner, name)
                for clause in node.named_children:
                    if clause.type in {"inherits_clause", "implements_clause"}:
                        for base in clause.named_children:
                            if base.type == "type":
                                location = make_location(base, file_path)
                                nested.heritage[location] = node_text(base)
                                graph.edges.append(
                                    CodeEdge(
                                        ident,
                                        f"{module}:{node_text(base)}",
                                        EdgeKind.INHERITS
                                        if clause.type == "inherits_clause"
                                        else EdgeKind.IMPLEMENTS,
                                        EdgeConfidence.INFERRED,
                                        location,
                                    )
                                )
                if node.type != "namespace_block":
                    containers[name.casefold()].add(ident)
                    containers[ident.split(":", 1)[-1].casefold()].add(ident)
                for child in node.named_children:
                    collect(child, ident)
                return
            if node.type in {"method_declaration", "constructor_declaration"}:
                name_node = node.child_by_field_name("name")
                declarations.append((node, owner, _name(name_node) if name_node else "New", None))
                return
            if node.type == "operator_declaration":
                symbol = node.child_by_field_name("name")
                # Recovery can split an invalid AndAlso into the valid And and an error.
                if symbol and not symbol.has_error and not any(c.is_error for c in node.children):
                    # Keep CType(...) syntax separate from the conversion declaration.
                    declarations.append((node, owner, f"Operator {_name(symbol)}", None))
                return
            if node.type == "field_declaration":
                for item in walk_owned(node):
                    if item.type == "variable_declarator":
                        member_shadows[owner].update(
                            _name(n).casefold() for n in item.children_by_field_name("name")
                        )
                return
            if node.type == "property_declaration":
                name_node = node.child_by_field_name("name")
                if name_node is not None:
                    for accessor in node.named_children:
                        if accessor.type in {"get_accessor", "set_accessor"}:
                            declarations.append(
                                (
                                    accessor,
                                    owner,
                                    f"{_name(name_node)}.{accessor.type.split('_')[0]}",
                                    node,
                                )
                            )
                return
            if node.type == "imports_statement":
                import_aliases.update(
                    _name(n).casefold() for n in node.children_by_field_name("alias")
                )
                namespace = node.child_by_field_name("namespace")
                if namespace is not None:
                    dependency = node_text(namespace)
                    if dependency not in graph.dependencies:
                        graph.dependencies.append(dependency)
                        graph.edges.append(
                            CodeEdge(
                                module,
                                dependency,
                                EdgeKind.IMPORTS,
                                location=make_location(node, file_path),
                            )
                        )
                return
            for child in node.named_children:
                collect(child, owner)

        collect(root, module)
        counts = Counter((owner, name.casefold()) for _, owner, name, _ in declarations)
        damaged_names, conditional_rows = (
            _recovery_barriers(root) if root.has_error else (set(), set())
        )
        intact: set[str] = set()

        def function(
            node: Node,
            ident: str,
            owner: str,
            name: str,
            kind: NodeKind = NodeKind.METHOD,
            inherited_shadows: set[str] | None = None,
            inherited_static: bool = False,
            property_node: Node | None = None,
        ) -> None:
            params = (
                _parameters(property_node) + _parameters(node)
                if property_node is not None
                else _parameters(node)
            )
            annotation = node.child_by_field_name("return_type")
            if property_node is not None and node.type == "get_accessor":
                clause = first_child_type(property_node, {"as_clause"})
                annotation = clause.child_by_field_name("type") if clause is not None else None
            return_type = TypeRef(node_text(annotation)) if annotation is not None else None
            modifiers = (property_node or node).child_by_field_name("modifiers")
            flags = node_text(modifiers).casefold().split() if modifiers is not None else []
            is_static = (
                inherited_static
                or bool(dict(graph.nodes[owner].attributes).get("vb_module"))
                or "shared" in flags
            )
            valid_args = (
                not params
                or len(params) == 1
                and params[0].type_ref is not None
                and params[0].type_ref.name.replace(" ", "").casefold()
                in {"string()", "system.string()"}
            )
            valid_return = return_type is None or return_type.name.casefold() in {
                "integer",
                "system.int32",
            }
            main = (
                kind == NodeKind.METHOD
                and name.casefold() == "main"
                and is_static
                and valid_args
                and valid_return
                and "async" not in flags
                and not node.has_error
            )
            shadows = (
                set(inherited_shadows or ())
                | import_aliases
                | member_shadows.get(owner, set())
                | {p.name.casefold() for p in params}
            )
            pending = list(node.named_children)
            while pending:
                current = pending.pop()
                if current.type == "lambda_expression":
                    continue
                if current.type in {
                    "dim_statement",
                    "variable_declarator",
                    "for_statement",
                    "for_each_statement",
                }:
                    shadows.update(
                        _name(n).casefold() for n in current.children_by_field_name("name")
                    )
                pending.extend(current.named_children)
            branches = []

            def scan(current: Node) -> None:
                if current.type == "lambda_expression":
                    lambda_name = f"<lambda>@{current.start_byte}"
                    function(
                        current,
                        f"{ident}.{lambda_name}",
                        ident,
                        lambda_name,
                        NodeKind.FUNCTION,
                        shadows,
                        is_static,
                    )
                    return
                if current.type == "new_expression":
                    annotation = current.child_by_field_name("type")
                    if annotation is not None:
                        constructions.append((ident, current, annotation))
                if current.type in {"dim_statement", "for_statement", "for_each_statement"}:
                    name_node = current.child_by_field_name("name")
                    if name_node is not None:
                        shadows.add(_name(name_node).casefold())
                if current.type in _BRANCHES:
                    condition = current.child_by_field_name("condition")
                    branches.append(
                        BranchInfo(
                            make_location(current, file_path),
                            node_text(condition) if condition else current.type,
                        )
                    )
                target = (
                    current.child_by_field_name("target") if current.type == "invocation" else None
                )
                if current.type == "call_statement":
                    expression = first_child_type(current, {"expression"})
                    if (
                        expression is not None
                        and len(expression.named_children) == 1
                        and expression.named_children[0].type in {"identifier", "member_access"}
                    ):
                        target = expression.named_children[0]
                if target is not None:
                    calls.append(
                        (
                            ident,
                            owner if kind == NodeKind.METHOD else lambda_container,
                            current,
                            target,
                            shadows,
                            is_static,
                        )
                    )
                for child in current.named_children:
                    scan(child)

            lambda_container = owner
            if kind == NodeKind.FUNCTION:
                lambda_container = callable_owners.get(owner, owner)
            callable_owners[ident] = owner if kind == NodeKind.METHOD else lambda_container
            nested.scope(node, ident, owner)
            graph.nodes[ident] = CodeUnit(
                id=ident,
                name=name,
                kind=kind,
                location=make_location(node, file_path),
                parameters=params,
                return_type=return_type,
                attributes=(("vb_shared", is_static), ("vb_main", main)),
            )
            add_contains_edge(graph, owner, ident)
            for child in node.named_children:
                scan(child)

            graph.nodes[ident] = replace(
                graph.nodes[ident],
                branches=tuple(branches),
                cyclomatic_complexity=1 + len(branches),
            )

        callable_owners: dict[str, str] = {}
        for node, owner, name, property_node in declarations:
            ident = child_id(owner, name)
            if counts[owner, name.casefold()] > 1 or ident in graph.nodes:
                ident += f"@{node.start_point.row + 1}_{node.start_point.column}"
            function(node, ident, owner, name, property_node=property_node)
            methods[owner, name.casefold()].append(ident)
            if (
                root.has_error
                and node.type == "method_declaration"
                and not node.has_error
                and node.parent is not None
                and node.parent.type in {"module_block", "class_block", "structure_block"}
                and node.start_point.row not in conditional_rows
            ):
                intact.add(ident)
        for caller, container, site, callee, shadows, is_static in calls:
            raw = node_text(callee)
            candidates: list[str] = []
            if callee.type == "identifier" and _name(callee).casefold() not in shadows:
                candidates = methods.get((container, _name(callee).casefold()), [])
                if is_static:
                    candidates = [
                        ident
                        for ident in candidates
                        if dict(graph.nodes[ident].attributes).get("vb_shared")
                    ]
            elif callee.type == "member_access":
                receiver = callee.child_by_field_name("object")
                member = callee.child_by_field_name("member")
                receiver_name = node_text(receiver).casefold() if receiver is not None else ""
                if receiver_name.split(".", 1)[0] in shadows:
                    owners = set()
                elif nested.affects(receiver_name):
                    target_owner = nested.resolve(caller, receiver_name)
                    owners = {target_owner} if target_owner else set()
                else:
                    owners = containers.get(receiver_name, set())
                if member is not None and len(owners) == 1:
                    candidates = [
                        ident
                        for ident in methods.get((next(iter(owners)), _name(member).casefold()), [])
                        if dict(graph.nodes[ident].attributes).get("vb_shared")
                    ]
            target = candidates[0] if len(candidates) == 1 else None
            # A syntax error in an unrelated sibling need not erase an intact
            # same-container call. Keep qualified and recovered sites uncertain.
            if root.has_error and not (
                callee.type == "identifier"
                and caller in intact
                and target in intact
                and _name(callee).casefold() not in damaged_names
            ):
                target = None
            graph.edges.append(
                CodeEdge(
                    caller,
                    target or f"{caller}.<dynamic>.{raw}",
                    EdgeKind.CALLS,
                    confidence=EdgeConfidence.INFERRED if target else EdgeConfidence.UNCERTAIN,
                    location=make_location(site, file_path),
                )
            )
        for caller, site, annotation in constructions:
            raw = node_text(annotation)
            # Generic arguments identify instantiation, not a different type body.
            namespace = first_child_type(annotation, {"namespace_name", "primitive_type"})
            if namespace is not None:
                raw = node_text(namespace)
            blocked = raw.split(".", 1)[0].casefold() in import_aliases
            enclosing = site.parent
            while enclosing is not None:
                parameters = first_child_type(enclosing, {"type_parameters"})
                if parameters is not None:
                    blocked = blocked or any(
                        parameter.type == "type_parameter"
                        and (name := parameter.child_by_field_name("name")) is not None
                        and _name(name).casefold() == raw.casefold()
                        for parameter in parameters.named_children
                    )
                enclosing = enclosing.parent
            graph.edges.append(
                CodeEdge(
                    caller,
                    f"{caller}.<constructor>.{raw}",
                    EdgeKind.CALLS,
                    EdgeConfidence.UNCERTAIN,
                    make_location(site, file_path),
                    (
                        ("constructor_type", raw),
                        ("binding_blocked", True),
                        ("constructor_shadowed", blocked),
                    ),
                )
            )
        _bind_constructions(graph, nested)
        collect_source_evidence(root, file_path, graph)
        return graph


def _bind_constructions(graph: CodeGraph, nested: NestedTypes) -> None:
    """Link a retained construction site only to one inspected type/constructor."""
    owners = {e.target_id: e.source_id for e in graph.edges if e.kind == EdgeKind.CONTAINS}
    types: dict[str, list[str]] = defaultdict(list)
    constructors: dict[str, list[str]] = defaultdict(list)
    recovery_files = {diagnostic.location.file_path for diagnostic in graph.parse_diagnostics}
    for unit in graph.nodes.values():
        if unit.kind in {NodeKind.CLASS, NodeKind.STRUCT}:
            types[unit.id.split(":", 1)[-1].casefold()].append(unit.id)
        elif unit.kind == NodeKind.METHOD and unit.name.casefold() == "new":
            constructors[owners.get(unit.id, "")].append(unit.id)
    edges = []
    for edge in graph.edges:
        attributes = dict(edge.attributes)
        raw = attributes.get("constructor_type")
        if isinstance(raw, str) and not attributes.get("binding_blocked"):
            # Directory merging can expose another type with this same name.
            edge = replace(
                edge,
                target_id=f"{edge.source_id}.<constructor>.{raw}",
                confidence=EdgeConfidence.UNCERTAIN,
                attributes=(*edge.attributes, ("binding_blocked", True)),
            )
        if (
            isinstance(raw, str)
            and not attributes.get("constructor_shadowed")
            and graph.nodes[edge.source_id].location.file_path not in recovery_files
        ):
            candidates = []
            if nested.affects(raw):
                target = nested.resolve(edge.source_id, raw)
                if target in graph.nodes and graph.nodes[target].kind in {
                    NodeKind.CLASS,
                    NodeKind.STRUCT,
                }:
                    candidates = [target]
            else:
                scope = owners.get(edge.source_id, "")
                while scope:
                    prefix = scope.split(":", 1)[-1] if ":" in scope else ""
                    candidates = types.get(f"{prefix}.{raw}".lstrip(".").casefold(), [])
                    if candidates:
                        break
                    scope = owners.get(scope, "")
            if len(candidates) == 1:
                targets = constructors.get(candidates[0], [])
                if len(targets) <= 1:
                    edge = replace(
                        edge,
                        target_id=targets[0] if targets else candidates[0],
                        confidence=EdgeConfidence.INFERRED,
                        attributes=tuple(
                            (k, v) for k, v in edge.attributes if k != "binding_blocked"
                        ),
                    )
        edges.append(edge)
    graph.edges[:] = edges
