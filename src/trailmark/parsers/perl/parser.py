"""Perl packages, subroutine bodies and conservative call sites."""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from dataclasses import replace
from functools import partial
from pathlib import Path

from tree_sitter import Node, Parser
from tree_sitter_language_pack import get_language

from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import BranchInfo, CodeUnit, NodeKind, Parameter, SourceLocation
from trailmark.parsers._common import (
    add_contains_edge,
    add_module_node,
    make_location,
    module_id_from_path,
    node_text,
    parse_directory,
)
from trailmark.parsers._evidence import collect_source_evidence
from trailmark.parsers._simple import descendants, first_child_type

_LOG = logging.getLogger(__name__)
_BRANCHES = {
    "conditional_statement",
    "elsif_clause",
    "loop_statement",
    "for_statement",
    "foreach_statement",
    "while_statement",
    "until_statement",
    "conditional_expression",
}


def _parameters(node: Node) -> tuple[Parameter, ...]:
    signature = first_child_type(node, {"signature"})
    if signature is None:
        return ()
    result = []
    for item in signature.named_children:
        name = first_child_type(item, {"scalar", "array", "hash"})
        if name is not None:
            default = item.child_by_field_name("default")
            result.append(
                Parameter(node_text(name), default=node_text(default) if default else None)
            )
    return tuple(result)


def _literal(node: Node) -> str | None:
    if node.type == "bareword":
        return node_text(node)
    if node.type in {"string_literal", "interpolated_string_literal"} and all(
        c.type == "string_content" and not c.named_children for c in node.named_children
    ):
        return "".join(node_text(c) for c in node.named_children)
    return None


def _words(node: Node) -> set[str]:
    """Recognize explicit import names and literal Exporter lists."""
    if node.type in {"parenthesized_expression", "list_expression"}:
        groups = [_words(child) for child in node.named_children if not child.is_extra]
        return set().union(*groups) if all(groups) else set()
    if node.type == "quoted_word_list":
        content = node.child_by_field_name("content")
        return set(node_text(content).split()) if content is not None else set()
    if node.type in {"string_literal", "interpolated_string_literal"}:
        value = _literal(node)
        if value:
            return {value}
    return set()


def _script_reference(node: Node, root: Node) -> tuple[str, str] | None:
    """Accept a literal qualified code reference in a top-level expression."""
    match = re.fullmatch(r"\\&((?:[A-Za-z_]\w*::)*[A-Za-z_]\w*)::([A-Za-z_]\w*)", node_text(node))
    if not match:
        return None
    parent = node.parent
    while parent and parent.type != "expression_statement":
        parent = parent.parent
    if parent and parent.parent == root:
        return match[1], match[2]
    return None


class _PackageImports:
    def __init__(self) -> None:
        self.modules: dict[str, str | None] = {}
        self.definitions: dict[tuple[str, str], str | None] = {}
        self.exports: set[tuple[str, str]] = set()
        self.uses: dict[SourceLocation, str] = {}
        self.calls: dict[SourceLocation, tuple[str, str, bool]] = {}
        self.references: list[tuple[str, str, str, SourceLocation]] = []

    def link(self, graph: CodeGraph) -> None:
        for index, edge in enumerate(graph.edges):
            if edge.location is None:
                continue
            if edge.kind == EdgeKind.IMPORTS and edge.location in self.uses:
                target = self.modules.get(self.uses[edge.location])
            elif edge.kind == EdgeKind.CALLS and edge.location in self.calls:
                package, name, qualified = self.calls[edge.location]
                if not self.modules.get(package) or not (
                    qualified or (package, name) in self.exports
                ):
                    continue
                target = self.definitions.get((package, name))
            else:
                continue
            if target is not None and target in graph.nodes:
                graph.edges[index] = replace(
                    edge, target_id=target, confidence=EdgeConfidence.INFERRED
                )

        for caller, package, name, location in self.references:
            target = self.definitions.get((package, name))
            if self.modules.get(package) and target is not None and target in graph.nodes:
                graph.edges.append(
                    CodeEdge(caller, target, EdgeKind.REFERENCES, EdgeConfidence.INFERRED, location)
                )


class PerlParser:
    """Extract Perl 5 source without executing imports, eval or generators."""

    @property
    def language(self) -> str:
        return "perl"

    def __init__(self) -> None:
        self._parser = Parser(get_language("perl"))

    def parse_directory(self, dir_path: str) -> CodeGraph:
        imports = _PackageImports()
        return parse_directory(
            partial(self._parse_file, imports),
            "perl",
            dir_path,
            (".pl", ".pm"),
            link_calls=imports.link,
        )

    def parse_file(self, file_path: str) -> CodeGraph:
        return self._parse_file(None, file_path)

    def _parse_file(self, imports: _PackageImports | None, file_path: str) -> CodeGraph:
        root = self._parser.parse(Path(file_path).read_bytes()).root_node
        if root.has_error:
            _LOG.warning("Perl syntax errors in %s; graph may be incomplete", file_path)
        module = module_id_from_path(file_path)
        graph = CodeGraph(language=self.language, root_path=file_path)
        add_module_node(root, file_path, module, graph)
        script = f"{module}:<script>"
        bindings: dict[tuple[str, str], list[str]] = defaultdict(list)
        lexical: dict[tuple[str, str], int] = {}
        parents: dict[str, str] = {}
        calls: list[tuple[str, str, Node]] = []
        branches: dict[str, list[BranchInfo]] = defaultdict(list)
        declared: dict[tuple[str, str], list[int]] = defaultdict(list)
        mutated = False
        unsafe_provider = root.has_error
        top_level: set[str] = set()
        uses: dict[tuple[str, str], int] = {}
        loads: dict[str, int] = {}
        references: list[tuple[str, str, Node]] = []
        disabled: set[tuple[str, str]] = set()
        named: dict[tuple[str, str], set[str]] = defaultdict(set)
        exports: dict[str, set[str]] = {}
        export_refs = 0

        def package_owner(package: str, site: Node) -> str:
            if package == "main":
                return module
            ident = f"{module}:{package.replace('::', '.')}"
            if ident not in graph.nodes:
                graph.nodes[ident] = CodeUnit(
                    id=ident,
                    name=package,
                    kind=NodeKind.NAMESPACE,
                    location=make_location(site, file_path),
                )
                add_contains_edge(graph, module, ident)
            return ident

        def dependency(target: str | None, site: Node) -> None:
            if target and target not in graph.dependencies:
                graph.dependencies.append(target)
                graph.edges.append(
                    CodeEdge(
                        module, target, EdgeKind.IMPORTS, location=make_location(site, file_path)
                    )
                )

        def function(node: Node, package: str, caller: str) -> None:
            name_node = node.child_by_field_name("name")
            anonymous = name_node is None
            name = node_text(name_node) if name_node else f"<lambda>@{node.start_byte}"
            is_lexical = bool(re.match(r"(?:my|state)\s+sub\b", node_text(node)))
            target_package = package
            if "::" in name:
                target_package, name = name.rsplit("::", 1)
            if is_lexical:
                lexical.setdefault((caller, name), node.start_byte)
            elif not anonymous:
                declared[target_package, name].append(node.start_byte)
            body = node.child_by_field_name("body")
            if body is None:
                return  # Forward declarations do not create duplicate implementations.
            owner = caller if anonymous or is_lexical else package_owner(target_package, node)
            ident = f"{owner}:{name}" if owner == module else f"{owner}.{name}"
            if ident in graph.nodes:
                ident += f"@{node.start_byte}"
            prototype = first_child_type(node, {"prototype"})
            graph.nodes[ident] = CodeUnit(
                id=ident,
                name=name,
                kind=NodeKind.FUNCTION,
                location=make_location(node, file_path),
                parameters=_parameters(node),
                attributes=(("perl_prototype", node_text(prototype)),)
                if prototype is not None
                else (),
            )
            add_contains_edge(graph, owner, ident)
            parents[ident] = caller
            if not is_lexical and not anonymous:
                bindings[target_package, name].append(ident)
                if node.parent == root:
                    top_level.add(ident)
            signature = first_child_type(node, {"signature"})
            if signature is not None:
                for parameter in signature.named_children:
                    default = parameter.child_by_field_name("default")
                    if default is not None:
                        scan(default, package, ident)
            # A qualified declaration changes symbol ownership, not the lexical
            # package in which its body and defaults were compiled.
            scan_children(body, package, ident)

        def scan_children(node: Node, package: str, caller: str) -> None:
            current_package = package
            for child in node.named_children:
                if child.type == "package_statement":
                    name_node = child.child_by_field_name("name")
                    if name_node is None:
                        continue
                    name = node_text(name_node)
                    ident = package_owner(name, child)
                    if imports is not None and node == root and name != "main":
                        expected = name.replace("::", "/") + ".pm"
                        imports.modules[name] = (
                            ident
                            if name not in imports.modules and Path(file_path).match(expected)
                            else None
                        )
                    block = first_child_type(child, {"block"})
                    if block is None:
                        current_package = name
                    else:
                        scan_children(block, name, caller)
                else:
                    scan(child, current_package, caller)

        def scan(node: Node, package: str, caller: str) -> None:
            nonlocal mutated, unsafe_provider, export_refs
            if node.type in {"subroutine_declaration_statement", "anonymous_subroutine_expression"}:
                function(node, package, caller)
                return
            if node.type in _BRANCHES:
                condition = node.child_by_field_name("condition")
                branches[caller].append(
                    BranchInfo(
                        make_location(node, file_path),
                        node_text(condition) if condition else node.type,
                    )
                )
            if node.type == "assignment_expression":
                left = node.child_by_field_name("left")
                if left is not None and (
                    left.type == "glob" or any(c.type == "glob" for c in descendants(left))
                ):
                    mutated = True
                    unsafe_provider = True
                right = node.child_by_field_name("right")
                if (
                    left is not None
                    and right is not None
                    and re.fullmatch(r"our\s+@EXPORT_OK", node_text(left))
                    and node.parent is not None
                    and node.parent.parent == root
                ):
                    exports[package] = _words(right)
            if node.type == "varname" and node_text(node) == "EXPORT_OK":
                export_refs += 1
            if node.type == "undef_expression" and any(
                c.type in {"function", "glob"} for c in descendants(node)
            ):
                mutated = True
                unsafe_provider = True
            if node.type == "eval_expression" and first_child_type(node, {"filename"}) is None:
                mutated = True
                # A block eval is parsed recursively. String eval during module
                # initialization can install or replace the exported symbols.
                if caller == script and first_child_type(node, {"block"}) is None:
                    unsafe_provider = True
            if node.type.endswith("_call_expression") or node.type in {
                "require_expression",
                "eval_expression",
            }:
                calls.append((caller, package, node))
            if (
                node.type == "expression_statement"
                and len(node.named_children) == 1
                and node.named_children[0].type == "bareword"
            ):
                calls.append((caller, package, node.named_children[0]))
            if (
                imports is not None
                and caller == script
                and node.type == "refgen_expression"
                and (reference := _script_reference(node, root))
            ):
                references.append((*reference, node))
            if node.type == "use_statement":
                name_node = node.child_by_field_name("module")
                if name_node is not None:
                    name = node_text(name_node)
                    dependency(name, node)
                    if (
                        imports is not None
                        and node.children[0].type == "use"
                        and node.parent == root
                    ):
                        imports.uses[make_location(node, file_path)] = name
                        # Even an empty import list loads the package at compile time.
                        loads[name] = 0
                        uses[package, name] = node.end_byte
                        if len(node.named_children) == 2:
                            for word in _words(node.named_children[1]):
                                named[package, word].add(name)
                    else:
                        disabled.add((package, name))
            if node.type == "require_expression" and node.named_children:
                module_name = node.named_children[0]
                dependency(_literal(module_name), node)
                statement = node.parent
                if (
                    imports is not None
                    and module_name.type == "bareword"
                    and statement is not None
                    and statement.type == "expression_statement"
                    and statement.parent == root
                    and not root.has_error
                ):
                    # A direct bareword require loads at runtime and imports no symbols.
                    name = node_text(module_name)
                    imports.uses[make_location(node, file_path)] = name
                    loads.setdefault(name, node.end_byte)
            if node.type == "eval_expression":
                filename = first_child_type(node, {"filename"})
                if filename is not None and filename.named_children:
                    dependency(_literal(filename.named_children[0]), node)
            scan_children(node, package, caller)

        graph.nodes[script] = CodeUnit(
            id=script,
            name="<script>",
            kind=NodeKind.FUNCTION,
            location=make_location(root, file_path),
        )
        add_contains_edge(graph, module, script)
        scan_children(root, "main", script)
        if imports is not None:
            if not mutated and not root.has_error:
                for package, name, reference in references:
                    loaded = loads.get(package)
                    if (
                        loaded is not None
                        and loaded <= reference.start_byte
                        and (package, name) not in declared
                    ):
                        imports.references.append(
                            (script, package, name, make_location(reference, file_path))
                        )
            for (package, name), ids in bindings.items():
                if (
                    unsafe_provider
                    or len(ids) != 1
                    or ids[0] not in top_level
                    or imports.modules.get(package) not in graph.nodes
                    or (package, name) in imports.definitions
                ):
                    imports.definitions[package, name] = None
                    continue
                imports.definitions[package, name] = ids[0]
                if (
                    export_refs == 1
                    and name in exports.get(package, set())
                    and named[package, "import"] == {"Exporter"}
                    and (package, "Exporter") not in disabled
                    and (package, "import") not in declared
                ):
                    imports.exports.add((package, name))
        for ident, unit in list(graph.nodes.items()):
            if unit.kind == NodeKind.FUNCTION:
                owned = branches[ident]
                graph.nodes[ident] = replace(
                    unit, branches=tuple(owned), cyclomatic_complexity=1 + len(owned)
                )
        for caller, package, call in calls:
            name_node = call if call.type == "bareword" else call.child_by_field_name("function")
            raw = node_text(name_node).lstrip("&") if name_node else node_text(call.children[0])
            qualified = "::" in raw
            target_package, name = raw.rsplit("::", 1) if qualified else (package, raw)
            scope = caller
            shadow = None
            if not qualified:
                while scope:
                    shadow = lexical.get((scope, raw))
                    if shadow is not None:
                        break
                    scope = parents.get(scope, "")
            if call.type == "bareword":
                positions = declared.get((target_package, name), []) if shadow is None else [shadow]
                if not any(position < call.start_byte for position in positions):
                    continue
            target = None
            if (
                not mutated
                and shadow is None
                and name_node is not None
                and re.fullmatch(r"(?:[A-Za-z_]\w*::)*[A-Za-z_]\w*", raw)
            ):
                candidates = bindings.get((target_package, name), [])
                if len(candidates) == 1:
                    target = candidates[0]
                elif (
                    imports is not None
                    and not candidates
                    and not root.has_error
                    and call.type
                    in {"function_call_expression", "ambiguous_function_call_expression"}
                ):
                    owners = {target_package} if qualified else named.get((package, raw), set())
                    if len(owners) == 1 and (target_package, name) not in declared:
                        provider = next(iter(owners))
                        position = uses.get((package, provider))
                        if (
                            position is not None
                            and position <= call.start_byte
                            and (package, provider) not in disabled
                        ):
                            imports.calls[make_location(call, file_path)] = (
                                provider,
                                name,
                                qualified,
                            )
            if call.type == "method_call_expression":
                invocant = call.child_by_field_name("invocant")
                method = call.child_by_field_name("method")
                receiver = node_text(invocant) if invocant else "?"
                raw = f"{receiver}->{node_text(method) if method else '?'}"
            elif call.type == "coderef_call_expression":
                raw = node_text(call)
            graph.edges.append(
                CodeEdge(
                    caller,
                    target or f"{caller}.<dynamic>.{raw}",
                    EdgeKind.CALLS,
                    confidence=EdgeConfidence.INFERRED if target else EdgeConfidence.UNCERTAIN,
                    location=make_location(call, file_path),
                )
            )
        collect_source_evidence(root, file_path, graph)
        return graph
