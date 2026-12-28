"""Rego language parser using tree-sitter."""

from __future__ import annotations

from dataclasses import replace
from functools import partial
from pathlib import Path

from tree_sitter import Language, Node, Parser

from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, NodeKind, NodeOrigin, Parameter, SourceLocation
from trailmark.parsers._common import (
    add_contains_edge,
    add_module_node,
    compute_complexity,
    first_child_by_type,
    make_location,
    module_id_from_path,
    node_text,
    parse_directory,
)
from trailmark.parsers._evidence import collect_source_evidence
from trailmark.parsers._simple import (
    add_call_edges,
    collect_branches_and_calls,
    descendants,
    named_children,
)
from trailmark.tree_sitter_custom._native import bundled_language

_EXTENSIONS = (".rego",)
_BRANCH_TYPES = frozenset({"literal"})
_CALL_TYPES = frozenset({"expr_call"})


class _PolicyImports:
    """Resolve data imports only to rules in selected, successfully parsed policies."""

    def __init__(self) -> None:
        self.aliases: dict[str, dict[str, str | None]] = {}
        self.calls: dict[SourceLocation, tuple[str, int]] = {}
        self.references: list[CodeEdge] = []

    def link(self, graph: CodeGraph) -> None:
        # A package may span files. Check every physical clause before using
        # the parameters of the merged logical node for a call or value read.
        inconsistent = {
            edge.source_id
            for edge in graph.edges
            if edge.kind == EdgeKind.CALLS
            and dict(edge.attributes).get("rego_clause")
            and (
                graph.nodes[edge.target_id].location.file_path not in self.aliases
                or len(graph.nodes[edge.source_id].parameters)
                != len(graph.nodes[edge.target_id].parameters)
            )
        }
        rules: dict[str, str | None] = {}
        for node in graph.nodes.values():
            if node.origin != NodeOrigin.SYNTHETIC:
                continue
            # A qualified member and a rule in a nested package can spell
            # the same path. Require one interpretation among selected files.
            name = node.id.replace(":", ".")
            rules[name] = (
                None if name in rules or name in graph.nodes or node.id in inconsistent else node.id
            )
        # Unimported dotted names must match the current package exactly.
        # A rule in a subpackage requires an explicit data path or import.
        rules.update({target: target for target in rules.values() if target is not None})
        for index, edge in enumerate(graph.edges):
            if edge.location is None or edge.location.file_path not in self.aliases:
                continue
            if edge.kind == EdgeKind.IMPORTS and edge.target_id.startswith("data."):
                name = edge.target_id.removeprefix("data.")
                target = rules.get(name, name)
                if (
                    target
                    and target in graph.nodes
                    and graph.nodes[target].location.file_path in self.aliases
                ):
                    graph.edges[index] = replace(edge, target_id=target)
                else:
                    graph.edges[index] = replace(edge, location=None)
            if edge.kind == EdgeKind.CALLS and edge.location in self.calls:
                name, arity = self.calls[edge.location]
                target = rules.get(name)
                if (
                    target is not None
                    and arity > 0
                    and len(graph.nodes[target].parameters) == arity
                ):
                    graph.edges[index] = replace(
                        edge, target_id=target, confidence=EdgeConfidence.INFERRED
                    )
                    continue
            # A qualified call initially carries the source spelling. That
            # spelling can also be the ID of an unrelated package.
            if (
                edge.kind == EdgeKind.CALLS
                and edge.target_id in graph.nodes
                and graph.nodes[edge.target_id].kind == NodeKind.MODULE
            ):
                graph.edges[index] = replace(
                    edge,
                    target_id=f"{edge.source_id}.$unresolved.{edge.target_id}",
                    confidence=EdgeConfidence.UNCERTAIN,
                    attributes=edge.attributes + (("binding_blocked", True),),
                )
        for ref in self.references:
            target = rules.get(ref.target_id)
            if target is not None and not graph.nodes[target].parameters:
                graph.edges.append(replace(ref, target_id=target))


class RegoParser:
    """Parses Rego policy files into CodeGraph using tree-sitter."""

    @property
    def language(self) -> str:
        return "rego"

    def __init__(self) -> None:
        self._parser = Parser(Language(bundled_language("rego")))

    def parse_file(self, file_path: str) -> CodeGraph:
        imports = _PolicyImports()
        graph = self._parse_file(imports, file_path)
        imports.link(graph)
        return graph

    def _parse_file(self, imports: _PolicyImports | None, file_path: str) -> CodeGraph:
        source = Path(file_path).read_bytes()
        tree = self._parser.parse(source)
        graph = CodeGraph(language="rego", root_path=file_path)
        module_id = module_id_from_path(file_path)
        if imports is not None and not tree.root_node.has_error:
            imports.aliases[file_path] = {}
        else:
            imports = None
        _visit_root(tree.root_node, file_path, module_id, graph, imports)
        collect_source_evidence(tree.root_node, file_path, graph, source=source)
        return graph

    def parse_directory(self, dir_path: str) -> CodeGraph:
        imports = _PolicyImports()
        return parse_directory(
            partial(self._parse_file, imports),
            "rego",
            dir_path,
            _EXTENSIONS,
            link_calls=imports.link,
        )


def _visit_root(
    root: Node,
    file_path: str,
    fallback_module_id: str,
    graph: CodeGraph,
    imports: _PolicyImports | None,
) -> None:
    module = _find_module(root)
    package_name = _package_name(module) if module is not None else ""
    module_id = package_name or fallback_module_id
    add_module_node(root, file_path, module_id, graph)
    if module is None:
        return
    rules = [
        rule
        for policy in named_children(module)
        if policy.type == "policy"
        for rule in named_children(policy)
        if rule.type == "rule"
    ]
    rule_names = frozenset(
        _rule_name(head)
        for rule in rules
        if (head := next((c for c in named_children(rule) if c.type == "rule_head"), None))
        is not None
    )
    for child in named_children(module):
        if child.type == "import":
            _extract_import(child, graph, module_id, file_path, imports)
        elif child.type == "policy":
            if imports is not None:
                aliases = imports.aliases[file_path]
                for name in rule_names:
                    prefix = name.partition(".")[0]
                    if prefix in aliases:
                        aliases[prefix] = None
            for rule in named_children(child):
                if rule.type == "rule":
                    _extract_rule(rule, file_path, module_id, graph, rule_names, imports)


def _find_module(root: Node) -> Node | None:
    if root.type == "module":
        return root
    for child in named_children(root):
        if child.type == "module":
            return child
    return None


def _package_name(module: Node | None) -> str:
    if module is None:
        return ""
    seen_package = False
    for child in named_children(module):
        if child.type == "package":
            seen_package = True
            continue
        if seen_package and child.type == "ref":
            return node_text(child)
    return ""


def _extract_rule(
    node: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
    rule_names: frozenset[str],
    imports: _PolicyImports | None,
) -> None:
    head = next((child for child in named_children(node) if child.type == "rule_head"), None)
    if head is None:
        return
    name = _rule_name(head)
    if not name:
        return
    rule_id = f"{module_id}:{name}"
    branches, calls = collect_branches_and_calls(
        node,
        file_path,
        branch_types=_BRANCH_TYPES,
        call_types=_CALL_TYPES,
    )
    position = (
        f"{module_id_from_path(file_path)}_{node.start_point.row + 1}_{node.start_point.column}"
    )
    clause_id = f"{rule_id}.$clause@{position}"
    graph.nodes[clause_id] = CodeUnit(
        id=clause_id,
        name="$clause",
        kind=NodeKind.FUNCTION,
        location=make_location(node, file_path),
        parameters=_rule_parameters(head),
        cyclomatic_complexity=compute_complexity(branches),
        branches=tuple(branches),
    )
    if rule_id not in graph.nodes:
        graph.nodes[rule_id] = CodeUnit(
            id=rule_id,
            name=name,
            kind=NodeKind.FUNCTION,
            origin=NodeOrigin.SYNTHETIC,
            location=make_location(node, file_path),
            parameters=_rule_parameters(head),
            attributes=(("regal_report", True),)
            if name == "report"
            and module_id.startswith("regal.rules.")
            and any(c.type == "contains" for c in named_children(head))
            else (),
            cyclomatic_complexity=1,
        )
        add_contains_edge(graph, module_id, rule_id)
    add_contains_edge(graph, rule_id, clause_id)
    graph.edges.append(
        CodeEdge(
            rule_id,
            clause_id,
            EdgeKind.CALLS,
            confidence=EdgeConfidence.INFERRED,
            location=make_location(node, file_path),
            attributes=(("rego_clause", True),),
        )
    )
    previous = len(graph.edges)
    add_call_edges(graph, calls, clause_id, module_id, file_path)
    root = node
    while root.parent is not None:
        root = root.parent
    if root.has_error:
        graph.edges[previous:] = [
            replace(
                e,
                target_id=f"{clause_id}.$recovery.{e.target_id}",
                confidence=EdgeConfidence.UNCERTAIN,
                attributes=e.attributes + (("binding_blocked", True),),
            )
            for e in graph.edges[previous:]
        ]
    else:
        _add_rule_references(
            node, head, clause_id, module_id, file_path, graph, rule_names, imports
        )


def _add_rule_references(
    rule: Node,
    head: Node,
    clause_id: str,
    module_id: str,
    file_path: str,
    graph: CodeGraph,
    rule_names: frozenset[str],
    imports: _PolicyImports | None,
) -> None:
    blocked = {
        node_text(variable)
        for arguments in descendants(head)
        if arguments.type == "rule_args"
        for variable in descendants(arguments)
        if variable.type == "var"
    }
    bodies = [child for child in rule.named_children if child.type == "rule_body"]
    binders: list[tuple[Node, set[str]]] = []
    # Indexed keys and "contains" values are head expressions too. Rule
    # arguments introduce parameters and must stay outside this traversal.
    expressions = bodies + [c for c in head.named_children if c.type in {"rule_head_comp", "term"}]
    for body in expressions:
        for node in descendants(body):
            introduced: set[str] = set()
            if node.type == "some_decl":
                introduced.update(
                    node_text(v)
                    for term in node.named_children
                    if term.type == "term"
                    for v in descendants(term)
                    if v.type == "var"
                )
            elif node.type == "expr_infix":
                operator = next(
                    (c for c in node.named_children if c.type == "infix_operator"), None
                )
                if operator is not None and any(
                    c.type == "assignment" for c in descendants(operator)
                ):
                    introduced.update(
                        node_text(v) for v in descendants(node.named_children[0]) if v.type == "var"
                    )
            if introduced:
                scope = node
                while scope != body and not scope.type.endswith("_compr"):
                    scope = scope.parent if scope.parent is not None else body
                binders.append((scope, introduced))
    aliases = imports.aliases[file_path] if imports is not None else {}
    for body in expressions:
        for ref in descendants(body):
            if ref.type != "ref" or not ref.named_children:
                continue
            first = ref.named_children[0]
            call = first if first.type == "expr_call" else None
            callee = call.child_by_field_name("func_name") if call is not None else None
            name = (
                callee.named_children[0] if callee is not None and callee.named_children else first
            )
            raw = node_text(name)
            if name.type != "var" or raw in blocked:
                continue
            if any(
                raw in names
                and (
                    scope.start_byte <= name.start_byte < scope.end_byte
                    or (body.type != "rule_body" and scope.type == "rule_body")
                )
                for scope, names in binders
            ):
                continue
            path = _static_path(callee or ref)
            qualified = None
            if raw == "data" and path.startswith("data."):
                qualified = path.removeprefix("data.")
            elif raw in aliases:
                base = aliases[raw]
                if not base:
                    continue
                qualified = base + path[len(raw) :]
            elif "." in path and (path in rule_names or raw not in rule_names):
                qualified = f"{module_id}:{path}"
            if imports is not None and qualified is not None:
                if call is not None:
                    args = call.child_by_field_name("func_arguments")
                    arity = sum(c.type == "expr" for c in args.named_children) if args else 0
                    imports.calls[make_location(call, file_path)] = (qualified, arity)
                else:
                    imports.references.append(
                        CodeEdge(
                            clause_id,
                            qualified,
                            EdgeKind.REFERENCES,
                            confidence=EdgeConfidence.INFERRED,
                            location=make_location(name, file_path),
                            attributes=(("reference_context", "policy"),),
                        )
                    )
                continue
            if call is not None or raw not in rule_names:
                continue
            parent = ref.parent
            if (
                parent is not None
                and parent.type == "expr_call"
                and ref == parent.named_children[0]
            ):
                continue
            graph.edges.append(
                CodeEdge(
                    clause_id,
                    f"{module_id}:{node_text(name)}",
                    EdgeKind.REFERENCES,
                    confidence=EdgeConfidence.INFERRED,
                    location=make_location(name, file_path),
                    attributes=(("reference_context", "policy"),),
                )
            )


def _static_path(node: Node) -> str:
    """Read a dotted name only up to the first argument or index."""
    parts: list[str] = []
    for child in node.named_children:
        if child.type == "comment":
            continue
        if child.type == "ref_arg":
            child = first_child_by_type(child, "ref_arg_dot") or child
        if child.type == "ref_arg_dot":
            child = first_child_by_type(child, "var") or child
        if child.type != "var":
            break
        parts.append(node_text(child))
    return ".".join(parts)


def _rule_name(head: Node) -> str:
    name = _static_path(head)
    member = head.child_by_field_name("member")
    if member is None:
        return name
    quoted = node_text(member)
    key = quoted[1:-1]
    return f"{name}.{key}" if key.isidentifier() and key.isascii() else f"{name}[{quoted}]"


def _rule_parameters(head: Node) -> tuple[Parameter, ...]:
    for child in descendants(head):
        if child.type == "rule_args":
            params = []
            for arg in named_children(child):
                if arg.type != "term":
                    continue
                text = node_text(arg)
                if text:
                    params.append(Parameter(name=text))
            return tuple(params)
    return ()


def _extract_import(
    node: Node, graph: CodeGraph, module_id: str, file_path: str, imports: _PolicyImports | None
) -> None:
    target = node.next_named_sibling
    if target is not None and target.type == "ref":
        text = node_text(target)
        graph.dependencies.append(text)
        location = None
        if imports is not None and text.startswith("data."):
            location = make_location(target, file_path)
            suffix = target.next_named_sibling
            alias = text.rsplit(".", 1)[-1]
            if suffix is not None and suffix.type == "as" and suffix.next_named_sibling is not None:
                alias = node_text(suffix.next_named_sibling)
            names = imports.aliases[file_path]
            names[alias] = text.removeprefix("data.") if alias not in names else None
        graph.edges.append(CodeEdge(module_id, text, EdgeKind.IMPORTS, location=location))
