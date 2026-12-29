"""Zig declarations and conservative direct-call extraction using tree-sitter."""

from __future__ import annotations

import ast
import dataclasses
import logging
import re
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

from tree_sitter import Node, Parser
from tree_sitter_language_pack import get_language

from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import (
    BranchInfo,
    CodeUnit,
    NodeKind,
    Parameter,
    SourceLocation,
    TypeRef,
)
from trailmark.parsers._common import (
    add_contains_edge,
    add_module_node,
    compute_complexity,
    make_location,
    module_id_from_path,
    node_text,
    parse_directory,
)
from trailmark.parsers._evidence import collect_source_evidence
from trailmark.parsers._signature_types import link_signature_types
from trailmark.parsers._simple import descendants, first_child_type

_LOG = logging.getLogger(__name__)
_BRANCHES = frozenset(
    {
        "if_statement",
        "if_expression",
        "while_statement",
        "while_expression",
        "for_statement",
        "for_expression",
        "switch_case",
    }
)


class ZigParser:
    """Parse Zig functions and named containers; do not evaluate comptime code."""

    @property
    def language(self) -> str:
        return "zig"

    def __init__(self) -> None:
        self._parser = Parser(get_language("zig"))

    def parse_file(self, file_path: str) -> CodeGraph:
        root = self._parser.parse(Path(file_path).read_bytes()).root_node
        if root.has_error:
            _LOG.warning("Zig syntax errors in %s; graph may be incomplete", file_path)
        graph = CodeGraph(language="zig", root_path=file_path)
        module = module_id_from_path(file_path)
        add_module_node(root, file_path, module, graph)
        extractor = _Extractor(graph, file_path, module)
        extractor.declarations(root, module)
        extractor.calls()
        link_signature_types(root, module, graph)
        collect_source_evidence(root, file_path, graph)
        return graph

    def parse_directory(self, dir_path: str) -> CodeGraph:
        return parse_directory(self.parse_file, "zig", dir_path, (".zig",))


def function_location(decl: Node, path: str) -> SourceLocation:
    """Keep the original Zig grammar's declaration span, which excludes pub."""
    location = make_location(decl, path)
    children = decl.children
    if len(children) > 1 and children[0].type == "pub":
        start = children[1].start_point
        return dataclasses.replace(location, start_line=start.row + 1, start_col=start.column)
    return location


class _Extractor:
    def __init__(self, graph: CodeGraph, path: str, module: str) -> None:
        self.graph = graph
        self.path = path
        self.module = module
        self.parents: dict[str, str] = {}
        self.bodies: list[tuple[str, str, Node]] = []
        self.bindings: dict[str, set[str]] = {}
        self.this_aliases: dict[str, set[str]] = {}
        self.duplicates: set[str] = set()
        self.containers: set[str] = set()
        self.fields: set[str] = set()
        self.parameter_paths: dict[tuple[str, int], tuple[str, ...]] = {}

    def child_id(self, owner: str, name: str) -> str:
        return f"{owner}:{name}" if owner == self.module else f"{owner}.{name}"

    def declarations(self, root: Node, owner: str) -> None:
        self.bindings[owner] = set()
        self.this_aliases[owner] = set()
        for decl in root.named_children:
            if decl.type == "function_declaration":
                self.function(decl, owner)
            elif decl.type == "container_field":
                field = decl.child_by_field_name("name")
                if field is not None:
                    self.fields.add(self.child_id(owner, _identifier(node_text(field))))
            elif decl.type == "variable_declaration":
                name_node = first_child_type(decl, {"identifier"})
                if name_node is None:
                    continue
                name = _identifier(node_text(name_node))
                if name in self.bindings[owner] or self.child_id(owner, name) in self.graph.nodes:
                    self.duplicates.add(self.child_id(owner, name))
                self.bindings[owner].add(name)
                if (
                    not decl.has_error
                    and any(child.type == "const" for child in decl.children)
                    and decl.named_children[-1].type == "builtin_function"
                    and decl.named_children[-1].text == b"@This()"
                ):
                    self.this_aliases[owner].add(name)
                # Only an immediate initializer container, not a container returned
                # by a function or a comptime expression, owns this declaration.
                container = first_child_type(
                    decl,
                    {
                        "struct_declaration",
                        "enum_declaration",
                        "union_declaration",
                        "opaque_declaration",
                    },
                )
                if container is not None:
                    kind = container.type.removesuffix("_declaration")
                    ident = self.child_id(owner, name)
                    if (
                        not decl.has_error
                        and kind != "opaque"
                        and any(child.type == "const" for child in decl.children)
                        and decl.child_by_field_name("type") != container
                    ):
                        self.containers.add(ident)
                    self.graph.nodes[ident] = CodeUnit(
                        id=ident,
                        name=name,
                        kind=NodeKind.ENUM if kind == "enum" else NodeKind.STRUCT,
                        location=make_location(decl, self.path),
                        attributes=(("zig_container_kind", kind),),
                    )
                    self.parents[ident] = owner
                    add_contains_edge(self.graph, owner, ident)
                    self.declarations(container, ident)
        # Imports anywhere in this lexical container, excluding function bodies,
        # are recorded separately below when traversing bodies.
        for decl in root.named_children:
            if decl.type == "variable_declaration":
                self.imports(decl)

    def function(self, decl: Node, owner: str) -> None:
        name_node = decl.child_by_field_name("name")
        if name_node is None:
            return
        name = _identifier(node_text(name_node))
        ident = self.child_id(owner, name)
        if ident in self.graph.nodes or name in self.bindings[owner]:
            self.duplicates.add(ident)
        params_node = first_child_type(decl, {"parameters"})
        parameters: list[Parameter] = []
        if params_node is not None:
            for index, param in enumerate(params_node.named_children):
                param_name = param.child_by_field_name("name")
                param_type = param.child_by_field_name("type")
                if param_name is not None or param_type is not None:
                    path = _read_only_path(param)
                    if path is not None:
                        self.parameter_paths[ident, len(parameters)] = path
                    parameters.append(
                        Parameter(
                            _identifier(node_text(param_name))
                            if param_name is not None
                            else f"$arg{index}",
                            TypeRef(node_text(param_type)) if param_type else None,
                        )
                    )
                elif node_text(param).strip() == "...":
                    parameters.append(Parameter("..."))
        result = decl.child_by_field_name("type")
        body = decl.child_by_field_name("body")
        branches = (
            [
                BranchInfo(make_location(n, self.path), node_text(n).split("{", 1)[0])
                for n in _body_nodes(body)
                if n.type in _BRANCHES
            ]
            if body
            else []
        )
        attributes = (
            ("zig_public", any(n.type == "pub" for n in decl.children)),
            ("zig_export", any(n.type == "export" for n in decl.children)),
            ("zig_extern", any(n.type == "extern" for n in decl.children)),
            ("variadic", any(p.name == "..." for p in parameters)),
        )
        self.graph.nodes[ident] = CodeUnit(
            id=ident,
            name=name,
            kind=NodeKind.FUNCTION if owner == self.module else NodeKind.METHOD,
            location=function_location(decl, self.path),
            parameters=tuple(parameters),
            return_type=TypeRef(node_text(result)) if result is not None else None,
            cyclomatic_complexity=compute_complexity(branches) if body else None,
            branches=tuple(branches),
            attributes=attributes,
        )
        add_contains_edge(self.graph, owner, ident)
        if body is not None:
            self.bodies.append((ident, owner, body))

    def imports(self, root: Node) -> None:
        for node in descendants(root):
            if node.type != "builtin_function" or not node.named_children:
                continue
            if node_text(node.named_children[0]) != "@import":
                continue
            args = first_child_type(node, {"arguments"})
            if args is None:
                continue
            literals = [n for n in descendants(args) if n.type == "string"]
            if len(literals) == 1:
                target = node_text(literals[0])[1:-1]
                if target not in self.graph.dependencies:
                    self.graph.dependencies.append(target)
                    self.graph.edges.append(
                        CodeEdge(
                            self.module,
                            target,
                            EdgeKind.IMPORTS,
                            location=make_location(node, self.path),
                        )
                    )

    def resolve(self, raw: str, owner: str, shadows: set[str]) -> tuple[str | None, bool]:
        parts = _path_parts(raw)
        if not parts:
            return None, True
        raw = ".".join(parts)
        if parts[0] in shadows or raw.startswith("@"):
            return None, parts[0] in shadows
        scope = owner
        while True:
            ident = self.child_id(scope, raw)
            target = self.graph.nodes.get(ident)
            if target is not None and target.kind in {NodeKind.FUNCTION, NodeKind.METHOD}:
                return ident, True
            if parts[0] in self.bindings.get(scope, set()):
                return None, True
            if scope == self.module:
                return None, False
            scope = self.parents[scope]

    def unique_binding(self, owner: str, name: str) -> str | None:
        """A declaration in both enclosing namespaces is ambiguous in Zig."""
        found = None
        scope = owner
        while True:
            if scope in self.duplicates:
                return None
            if name in self.bindings[scope] or self.child_id(scope, name) in self.graph.nodes:
                if found is not None:
                    return None
                found = scope
            if scope == self.module:
                return found
            scope = self.parents[scope]

    def parameter_container(
        self, ident: str, index: int, owner: str, shadows: set[str]
    ) -> str | None:
        """Resolve the annotation in the declaring function's lexical namespace."""
        path = self.parameter_paths.get((ident, index))
        if path is None or (path and path[0] in shadows):
            return None
        scope = self.unique_binding(owner, path[0]) if path else owner
        if scope is None:
            return None
        for part in path:
            child = self.child_id(scope, part)
            if child in self.duplicates:
                return None
            if part in self.this_aliases[scope]:
                continue
            if child not in self.containers:
                return None
            scope = child
        return scope if scope in self.containers and scope not in self.duplicates else None

    def receiver_member(
        self,
        call: Node,
        owner: str,
        receiver: _Receiver | None,
        aliases: set[str],
        parameters: dict[str, str],
    ) -> str | None:
        """Only a direct member of the receiver's exact container can match."""
        function = call.child_by_field_name("function")
        if function is None or function.type != "field_expression":
            return None
        obj = function.child_by_field_name("object")
        member = function.child_by_field_name("member")
        if obj is None or obj.type != "identifier" or member is None:
            return None
        name = _identifier(node_text(obj))
        if name in parameters:
            owner = parameters[name]
        elif name not in aliases and (receiver is None or name != receiver.name):
            return None
        target = self.child_id(owner, _identifier(node_text(member)))
        unit = self.graph.nodes.get(target)
        if (
            target in self.duplicates
            or unit is None
            or unit.kind not in {NodeKind.FUNCTION, NodeKind.METHOD}
        ):
            return None
        if name in parameters:
            arguments = call.child_by_field_name("arguments")
            if (
                target in self.fields
                or arguments is None
                or dict(unit.attributes).get("variadic")
                or len(unit.parameters)
                != 1 + sum(c.type != "comment" for c in arguments.named_children)
                or self.parameter_container(target, 0, owner, {p.name for p in unit.parameters})
                != owner
            ):
                return None
        elif receiver is not None and name == receiver.name:
            expected = _this_parameter(unit.parameters, aliases)
            if expected is None or (expected.mutable and not receiver.mutable):
                return None
        return target

    def calls(self) -> None:
        for ident, owner, body in self.bodies:
            self.imports(body)
            parameters = self.graph.nodes[ident].parameters
            local_shadows: set[str] = set()
            # Without flow/type evaluation, any local binding or capture of a
            # name makes calls through that name uncertain throughout the body.
            for node in _body_nodes(body):
                if node.type == "variable_declaration":
                    for child in node.children:
                        if child.type not in {"const", "var"}:
                            continue
                        binding = child.next_named_sibling
                        while binding is not None and binding.type == "comment":
                            binding = binding.next_named_sibling
                        if binding is not None and binding.type == "identifier":
                            local_shadows.add(_identifier(node_text(binding)))
                elif node.type == "payload":
                    local_shadows.update(
                        _identifier(node_text(n))
                        for n in descendants(node)
                        if n.type == "identifier"
                    )
            aliases = {
                name
                for name in self.this_aliases[owner]
                if self.child_id(owner, name) not in self.duplicates
            }
            counts = Counter(p.name for p in parameters)
            shadows = local_shadows.union(counts)
            aliases.difference_update(shadows)
            receiver = _this_parameter(parameters, aliases)
            if receiver is not None and receiver.name in local_shadows:
                receiver = None
            typed_parameters = {
                p.name: container
                for index, p in enumerate(parameters)
                if p.name != "_"
                and p.name not in local_shadows
                and counts[p.name] == 1
                and ident not in self.duplicates
                and (container := self.parameter_container(ident, index, owner, shadows))
                is not None
            }
            recovery = body.has_error
            local_types = _local_types(body, parameters)
            for node in _body_nodes(body):
                if node.type != "arguments" or node.parent is None:
                    continue
                parent = node.parent
                raw = node_text(parent)[: node.start_byte - parent.start_byte].strip()
                typed = _typed_callee(parent, local_types)
                target, bound = self.resolve(typed or raw, owner, shadows)
                if target is None and (aliases or typed_parameters):
                    target = self.receiver_member(
                        parent, owner, receiver, aliases, typed_parameters
                    )
                    if target is not None:
                        typed = target
                if recovery:
                    target, bound = None, True
                # Dotted identities prevent the directory heuristic from binding
                # a callback or unknown receiver to an unrelated free function.
                unresolved = (
                    f"{ident}.<dynamic>.{raw}"
                    if bound and target is None and "." not in raw
                    else raw
                )
                self.graph.edges.append(
                    CodeEdge(
                        ident,
                        target or unresolved,
                        EdgeKind.CALLS,
                        confidence=EdgeConfidence.INFERRED
                        if target and typed
                        else EdgeConfidence.CERTAIN
                        if target
                        else EdgeConfidence.UNCERTAIN,
                        location=make_location(node, self.path),
                        attributes=(
                            ("binding_blocked", bound and target is None),
                            ("syntax_recovery", recovery),
                        ),
                    )
                )


@dataclasses.dataclass(frozen=True)
class _Receiver:
    name: str
    mutable: bool


def _read_only_path(parameter: Node) -> tuple[str, ...] | None:
    """Keep a named value or single *const pointer. An empty path denotes @This()."""
    annotation = parameter.child_by_field_name("type")
    if (
        annotation is None
        or parameter.has_error
        or any(c.type == "comptime" for c in parameter.children)
    ):
        return None
    if annotation.type == "pointer_type":
        parts = annotation.children
        if len(parts) != 3 or parts[0].type != "*" or parts[1].type != "const":
            return None
        annotation = parts[2]
    if annotation.type == "builtin_function" and annotation.text == b"@This()":
        return ()
    if annotation.type not in {"identifier", "field_expression"}:
        return None
    return tuple(_path_parts(node_text(annotation))) or None


def _this_parameter(parameters: tuple[Parameter, ...], aliases: set[str]) -> _Receiver | None:
    if not aliases or not parameters or parameters[0].type_ref is None:
        return None
    raw = parameters[0].type_ref.name
    name = re.sub(r"^\*\s*(?:const\s+)?", "", raw).strip()
    if _identifier(name) not in aliases or parameters[0].name == "_":
        return None
    return _Receiver(parameters[0].name, raw.startswith("*") and raw[1:].lstrip() == name)


def _body_nodes(body: Node) -> Iterator[Node]:
    """Do not attribute nested container methods to an enclosing function."""
    stack = list(reversed(body.named_children))
    while stack:
        node = stack.pop()
        if node.type in {
            "struct_declaration",
            "enum_declaration",
            "union_declaration",
            "opaque_declaration",
            "function_declaration",
        }:
            continue
        yield node
        stack.extend(reversed(node.named_children))


def _identifier(raw: str) -> str:
    if raw.startswith('@"'):
        try:
            raw = ast.literal_eval(raw[1:])
        except (ValueError, SyntaxError):
            return raw
    return raw.replace("\\", "\\\\").replace(".", "\\.")


def _path_parts(raw: str) -> list[str]:
    """Use identifier tokens so whitespace and quoted dots do not split names."""
    tokens = re.findall(r'@"(?:\\.|[^"\\])*"|@[A-Za-z_]\w*|[A-Za-z_]\w*|\.', raw)
    if re.sub(r'@"(?:\\.|[^"\\])*"|@[A-Za-z_]\w*|[A-Za-z_]\w*|\.|\s+', "", raw):
        return []
    if not tokens or any(part != "." for part in tokens[1::2]):
        return []
    return [_identifier(token) for token in tokens[::2]]


def _local_types(body: Node, parameters: tuple[Parameter, ...]) -> dict[str, tuple[str, Node]]:
    """Use only one explicitly typed local binding; captures and duplicates block it."""
    bindings: dict[str, list[tuple[str, Node] | None]] = {p.name: [None] for p in parameters}
    for node in _body_nodes(body):
        if node.type == "payload":
            for name in descendants(node):
                if name.type == "identifier":
                    bindings.setdefault(_identifier(node_text(name)), []).append(None)
        elif node.type == "variable_declaration":
            name = first_child_type(node, {"identifier"})
            if name is None:
                continue
            annotation = node.child_by_field_name("type")
            raw = node_text(annotation) if annotation is not None else ""
            raw = re.sub(r"^\*\s*(?:const\s+)?", "", raw).strip()
            parts = _path_parts(raw)
            binding = (
                (".".join(parts), node)
                if parts and node.parent is not None and node.parent.type == "block"
                else None
            )
            bindings.setdefault(_identifier(node_text(name)), []).append(binding)
    return {name: items[0] for name, items in bindings.items() if len(items) == 1 and items[0]}


def _typed_callee(call: Node, local_types: dict[str, tuple[str, Node]]) -> str | None:
    function = call.child_by_field_name("function")
    if function is None or function.type != "field_expression":
        return None
    receiver = function.child_by_field_name("object")
    member = function.child_by_field_name("member")
    if member is None:
        return None
    if receiver is None:
        declaration = call.parent
        if declaration is None or declaration.type != "variable_declaration":
            return None
        name = first_child_type(declaration, {"identifier"})
        if name is None or declaration.named_children[-1] != call:
            return None
    elif receiver.type == "identifier":
        name = receiver
    else:
        return None
    binding = local_types.get(_identifier(node_text(name)))
    if binding is None:
        return None
    type_name, declaration = binding
    scope = declaration.parent
    if scope is None or not (
        declaration.start_byte < call.start_byte < scope.end_byte
        and scope.start_byte <= call.start_byte
    ):
        return None
    return f"{type_name}.{_identifier(node_text(member))}"
