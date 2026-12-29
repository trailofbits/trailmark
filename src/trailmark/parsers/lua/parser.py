"""Lua declarations, lexical bindings, and conservative call graphs."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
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
    compute_complexity,
    make_location,
    module_id_from_path,
    node_text,
    parse_directory,
    planned_root,
    planned_source,
)
from trailmark.parsers._evidence import collect_source_evidence
from trailmark.parsers._simple import first_child_type
from trailmark.parsers._walk import walk_owned

_LOG = logging.getLogger(__name__)
_FUNCTIONS = frozenset({"function_declaration", "function_definition"})
_BRANCHES = frozenset(
    {"if_statement", "elseif_statement", "while_statement", "for_statement", "repeat_statement"}
)


@dataclass
class _Table:
    methods: dict[str, list[tuple[str, int, Node]]] = field(default_factory=dict)
    writes: set[str] = field(default_factory=set)
    escaped: bool = False
    require_id: int | None = None


@dataclass
class _Binding:
    available: int
    target: str | None = None
    reassigned: bool = False
    table: _Table | None = None
    initializer: Node | None = None


@dataclass
class _Scope:
    parent: _Scope | None = None
    bindings: dict[str, list[_Binding]] = field(default_factory=dict)

    def add(self, name: str, binding: _Binding) -> None:
        self.bindings.setdefault(name, []).append(binding)

    def lookup(self, name: str, position: int) -> _Binding | None:
        scope: _Scope | None = self
        while scope is not None:
            candidates = [b for b in scope.bindings.get(name, []) if b.available <= position]
            if candidates:
                return candidates[-1]
            scope = scope.parent
        return None


class _RequiredTables:
    """Match a literal require to one selected file returning a local table."""

    def __init__(self) -> None:
        self.methods: dict[tuple[str, str], str] = {}
        self.calls: dict[SourceLocation, tuple[str, str]] = {}
        self.escaped: set[str] = set()
        self.writes: set[tuple[str, str]] = set()

    def link(self, graph: CodeGraph) -> None:
        for index, edge in enumerate(graph.edges):
            if edge.kind != EdgeKind.CALLS or edge.location is None:
                continue
            key = self.calls.get(edge.location)
            if key is None or key[0] in self.escaped or key in self.writes:
                continue
            target = self.methods.get(key)
            if target is not None and target in graph.nodes:
                graph.edges[index] = replace(
                    edge, target_id=target, confidence=EdgeConfidence.INFERRED
                )


def _module_target(name: str) -> str | None:
    root = planned_root()
    parts = name.split(".")
    if root is None or not all(part.isidentifier() for part in parts):
        return None
    path = root.joinpath(*parts)
    matches = [
        source[0]
        for candidate in (path.with_suffix(".lua"), path / "init.lua")
        if (source := planned_source(str(candidate))) is not None and source[1] == "lua"
    ]
    return matches[0] if len(matches) == 1 else None


class LuaParser:
    """Parse Lua source without evaluating tables, metatables, or callbacks."""

    @property
    def language(self) -> str:
        return "lua"

    def __init__(self) -> None:
        self._parser = Parser(get_language("lua"))

    def parse_file(self, file_path: str) -> CodeGraph:
        return self._parse_file(None, file_path)

    def _parse_file(self, imports: _RequiredTables | None, file_path: str) -> CodeGraph:
        root = self._parser.parse(Path(file_path).read_bytes()).root_node
        if root.has_error:
            _LOG.warning("Lua syntax errors in %s; graph may be incomplete", file_path)
        module = module_id_from_path(file_path)
        graph = CodeGraph(language="lua", root_path=file_path)
        add_module_node(root, file_path, module, graph)
        extractor = _Extractor(graph, module, file_path, None if root.has_error else imports)
        extractor.chunk(root)
        collect_source_evidence(root, file_path, graph)
        extractor.protected_calls()
        return graph

    def parse_directory(self, dir_path: str) -> CodeGraph:
        imports = _RequiredTables()
        return parse_directory(
            partial(self._parse_file, imports), "lua", dir_path, (".lua",), link_calls=imports.link
        )


def _owned_nodes(root: Node) -> Iterator[Node]:
    for node in walk_owned(root, include_root=False, boundaries=_FUNCTIONS):
        if node.type not in _FUNCTIONS:
            yield node


def _unparenthesized(node: Node) -> Node:
    while node.type == "parenthesized_expression" and len(node.named_children) == 1:
        node = node.named_children[0]
    return node


def _receiver_root(node: Node) -> Node:
    node = _unparenthesized(node)
    while (table := node.child_by_field_name("table")) is not None:
        node = _unparenthesized(table)
    return node


def _loader_write(node: Node, top_level: bool, loader: str) -> bool:
    """Recognize loader replacements and changes to the require search machinery."""
    while (table := node.child_by_field_name("table")) is not None:
        table = _unparenthesized(table)
        if table.type == "identifier":
            root = node_text(table)
            if root not in {"package", "_G", "_ENV"}:
                return False
            if root == "package" and loader != "require":
                return False
            field = node.child_by_field_name("field") or node.child_by_field_name("method")
            if node.type == "bracket_index_expression" or field is None:
                return True
            if root == "package":
                return node_text(field) in {"loaded", "preload", "loaders", "searchers"} or (
                    top_level and node_text(field) == "path"
                )
            return node_text(field) == loader
        node = table
    return False


def _value_names(node: Node) -> Iterator[str]:
    """Names whose values can escape through an expression or container."""
    pending = [node]
    while pending:
        value = _unparenthesized(pending.pop())
        if value.type == "identifier":
            yield node_text(value)
        elif value.type not in {
            "function_call",
            "dot_index_expression",
            "method_index_expression",
            "bracket_index_expression",
            "function_definition",
        }:
            pending.extend(reversed(value.named_children))


def _escape_tables(value: Node, scope: _Scope, position: int) -> None:
    for name in _value_names(value):
        binding = scope.lookup(name, position)
        if binding is not None and binding.table is not None:
            binding.table.escaped = True


type _Visit = tuple[Node, _Scope, str]


def _children(node: Node, scope: _Scope, owner: str) -> Iterator[_Visit]:
    for child in node.named_children:
        yield child, scope, owner


def _loop_children(node: Node, scope: _Scope, owner: str) -> Iterator[_Visit]:
    nested = _Scope(scope)
    body = node.child_by_field_name("body")
    clause = node.child_by_field_name("clause")
    if clause is not None:
        # Iterator and range expressions see the outer scope.
        yield clause, scope, owner
        variables = first_child_type(clause, {"variable_list"}) or clause
        for name in variables.children_by_field_name("name"):
            nested.add(node_text(name), _Binding(body.start_byte if body else node.start_byte))
    if body is not None:
        yield from _children(body, nested, owner)
    # A repeat condition sees the locals declared in the loop body.
    condition = node.child_by_field_name("condition")
    if condition is not None:
        yield condition, nested, owner


def _table_functions(value: Node) -> Iterator[tuple[str, Node]]:
    if value.type != "table_constructor":
        return
    for item in value.named_children:
        key = item.child_by_field_name("name")
        function = item.child_by_field_name("value")
        if (
            key is not None
            and key.type == "identifier"
            and function is not None
            and function.type == "function_definition"
        ):
            yield node_text(key), function


def _remaining_values(expressions: Node, handled: set[int]) -> Iterator[Node]:
    """Skip function bodies already visited under their assigned names."""
    pending = list(reversed(expressions.named_children))
    while pending:
        child = pending.pop()
        if child.id in handled:
            continue
        if child.type in {"table_constructor", "field"}:
            pending.extend(reversed(child.named_children))
        else:
            yield child


def _parameters(node: Node, name: Node | None) -> list[Parameter]:
    params = []
    if name is not None and name.type == "method_index_expression":
        params.append(Parameter("self"))
    parameters = node.child_by_field_name("parameters")
    if parameters is not None:
        params.extend(
            Parameter(node_text(p))
            for p in parameters.named_children
            if p.type in {"identifier", "vararg_expression"}
        )
    return params


def _readonly_metatable(arguments: Node) -> bool:
    if len(arguments.named_children) != 2:
        return False
    metatable = arguments.named_children[1]
    return metatable.type == "table_constructor" and all(
        (name := field.child_by_field_name("name")) is not None
        and name.type == "identifier"
        and not any(child.type == "[" for child in field.children)
        and node_text(name) in {"__call", "__metatable"}
        for field in metatable.named_children
        if field.type == "field"
    )


def _captured_in_closure(body: Node, name: str) -> bool:
    """Nested functions can hand a captured parameter to a writer at any time."""
    return any(
        child.type == "identifier" and node_text(child) == name
        for nested in walk_owned(body, include_root=False, boundaries=_FUNCTIONS)
        if nested.type in _FUNCTIONS
        for child in walk_owned(nested, include_root=False)
    )


def _exposes_parameter(node: Node, name: str) -> bool:
    """Recognize direct writes and aliases. Check calls separately."""
    if node.type == "identifier" and node_text(node) == name:
        value = node
        while value.parent is not None and value.parent.type == "parenthesized_expression":
            value = value.parent
        parent = value.parent
        # Only a direct argument or a field read can preserve a read-only table.
        return parent is None or not (
            parent.type == "arguments"
            or parent.type in {"dot_index_expression", "bracket_index_expression"}
            and parent.child_by_field_name("table") == value
        )
    if node.type == "assignment_statement":
        variables = first_child_type(node, {"variable_list"})
        if variables is not None and any(
            target.type != "identifier" and node_text(_receiver_root(target)) == name
            for target in variables.children_by_field_name("name")
        ):
            return True
    if node.type in {"assignment_statement", "return_statement"}:
        values = first_child_type(node, {"expression_list"})
        return values is not None and any(name in _value_names(v) for v in values.named_children)
    return False


class _Extractor:
    def __init__(
        self, graph: CodeGraph, module: str, path: str, imports: _RequiredTables | None
    ) -> None:
        self.graph = graph
        self.module = module
        self.path = path
        self.pending: list[tuple[str, Node, _Scope]] = []
        self.writes: list[tuple[str, int, _Scope]] = []
        self.globals: dict[str, list[str]] = {}
        self.functions: dict[str, tuple[Node, _Scope]] = {}
        self.function_scopes: dict[int, _Scope] = {}
        self.function_parameters: dict[int, list[str]] = {}
        self.node_scopes: dict[int, _Scope] = {}
        self.method_tables: dict[int, _Table] = {}
        self.global_writes: set[str] = set()
        self.imports = imports
        self.import_tables: dict[int, _Table] = {}
        self.import_targets: dict[int, str] = {}
        self.loader_changed = False
        self.dofile_changed = False

    def child_id(self, owner: str, name: str, node: Node) -> str:
        ident = f"{owner}:{name}" if owner == self.module else f"{owner}.{name}"
        return f"{ident}@{node.start_byte}" if ident in self.graph.nodes else ident

    def chunk(self, root: Node) -> None:
        ident = f"{self.module}:<chunk>"
        self.unit(root, ident, "<chunk>", NodeKind.FUNCTION, (), root)
        add_contains_edge(self.graph, self.module, ident)
        scope = _Scope()
        self.scan(root, scope)
        for name, position, write_scope in self.writes:
            binding = write_scope.lookup(name, position)
            if binding is None:
                self.global_writes.add(name)
            else:
                binding.reassigned = True
        self.table_escapes()
        self.export_table(root, scope)
        for owner, node, call_scope in self.pending:
            callee = node.child_by_field_name("name")
            if callee is None:
                continue
            raw = node_text(callee)
            target, confidence = self._resolve_call(owner, node, callee, raw, call_scope)
            # A unique function in another file says nothing about globals or receiver tables.
            self.graph.edges.append(
                CodeEdge(
                    owner,
                    target or f"{owner}.<dynamic>.{raw}",
                    EdgeKind.CALLS,
                    confidence=confidence,
                    location=make_location(node, self.path),
                )
            )

    def protected_calls(self) -> None:
        """Resolve the function operand of pcall/xpcall in the call's lexical scope."""
        for owner, node, scope in self.pending:
            callee = node.child_by_field_name("name")
            if not callee or callee.text not in {b"pcall", b"xpcall"}:
                continue
            name = node_text(callee)
            if (
                scope.lookup(name, node.start_byte)
                or name in self.globals
                or name in self.global_writes
                or "_ENV" in self.global_writes
            ):
                continue
            args = node.child_by_field_name("arguments")
            if not args or not args.named_children:
                continue
            arg = _unparenthesized(args.named_children[0])
            if arg.type == "function_definition":
                target = make_location(arg, self.path)
            elif arg.type == "identifier":
                resolved = self._identifier_target(node_text(arg), scope, node.start_byte)
                if not resolved or resolved[0] not in self.graph.nodes:
                    continue
                target = self.graph.nodes[resolved[0]].location
            else:
                continue
            facts = self.graph.error_evidence[owner]
            self.graph.error_evidence[owner] = replace(
                facts,
                protected_calls=(*facts.protected_calls, (make_location(node, self.path), target)),
            )

    def _resolve_call(
        self, owner: str, call: Node, callee: Node, raw: str, scope: _Scope
    ) -> tuple[str | None, EdgeConfidence]:
        if callee.type == "identifier":
            target = self._identifier_target(raw, scope, call.start_byte)
            if target is not None:
                return target
            if raw == "require" and self._uses_loader(raw, scope, call.start_byte):
                self.import_node(call)
            if raw == "dofile" and self._uses_loader(raw, scope, call.start_byte):
                self._dofile(call)
        elif callee.type in {"dot_index_expression", "method_index_expression"}:
            member = self.table_member(raw, scope, call.start_byte)
            if member is not None:
                target_id = self._method_target(owner, call, *member)
                if target_id is not None:
                    return target_id, EdgeConfidence.INFERRED
        return None, EdgeConfidence.UNCERTAIN

    def _identifier_target(
        self, name: str, scope: _Scope, position: int
    ) -> tuple[str, EdgeConfidence] | None:
        binding = scope.lookup(name, position)
        if binding is not None:
            if binding.target and not binding.reassigned:
                return binding.target, EdgeConfidence.CERTAIN
            return None
        targets = self.globals.get(name, [])
        if (
            len(targets) == 1
            and name not in self.global_writes
            and "_ENV" not in self.global_writes
            and scope.lookup("_ENV", position) is None
        ):
            return targets[0], EdgeConfidence.INFERRED
        return None

    def _uses_loader(self, name: str, scope: _Scope, position: int) -> bool:
        binding = scope.lookup(name, position)
        if binding is None:
            return self.unshadowed(name, scope, position)
        # A local copy of the original loader is common in Lua modules.
        value = binding.initializer
        return (
            not binding.reassigned
            and value is not None
            and value.type == "identifier"
            and node_text(value) == name
            and self.unshadowed(name, scope, value.start_byte)
        )

    def _dofile(self, call: Node) -> None:
        """Capture a plain path and any selected file under the source root."""
        if self.dofile_changed or call.has_error:
            return
        args = call.child_by_field_name("arguments")
        if not args:
            return
        values = [n for n in args.named_children if not n.is_extra]
        if len(values) != 1 or values[0].type != "string":
            return
        content = values[0].child_by_field_name("content")
        if not content:
            return
        raw = node_text(content)
        if (
            not raw.lower().endswith(".lua")
            or raw.startswith("/")
            or any(c in raw for c in "\\\r\n\0:")
            or ".." in raw.split("/")
        ):
            return
        path = None
        if (root := planned_root()) is not None:
            candidate = str(root / raw)
            if (entry := planned_source(candidate)) and entry[1] == "lua":
                path = candidate
        self.graph._parse_state.lua_loads[make_location(call, self.path)] = raw, path

    def _method_target(self, owner: str, call: Node, table: _Table, name: str) -> str | None:
        if table.require_id is not None:
            provider = self.import_targets.get(table.require_id)
            if provider is not None and self.imports is not None:
                self.imports.calls[make_location(call, self.path)] = (provider, name)
            return None
        definitions = table.methods.get(name, [])
        if table.escaped or name in table.writes or len(definitions) != 1:
            return None
        ident, available, _ = definitions[0]
        if owner == f"{self.module}:<chunk>" and available > call.start_byte:
            return None
        return ident

    def export_table(self, root: Node, scope: _Scope) -> None:
        if self.imports is None:
            return
        returns = [n for n in _owned_nodes(root) if n.type == "return_statement"]
        if len(returns) != 1 or returns[0].parent != root:
            return
        values = first_child_type(returns[0], {"expression_list"})
        if values is None or len(values.named_children) != 1:
            return
        value = _unparenthesized(values.named_children[0])
        if value.type != "identifier":
            return
        binding = scope.lookup(node_text(value), value.start_byte)
        if binding is None or binding.reassigned or binding.table is None:
            return
        table = binding.table
        if table.require_id is not None or table.escaped:
            return
        for name, definitions in table.methods.items():
            if name not in table.writes and len(definitions) == 1:
                self.imports.methods[self.module, name] = definitions[0][0]

    def table_member(self, raw: str, scope: _Scope, position: int) -> tuple[_Table, str] | None:
        parts = raw.replace(":", ".").split(".")
        if len(parts) != 2 or not all(part.isidentifier() for part in parts):
            return None
        binding = scope.lookup(parts[0], position)
        return (
            (binding.table, parts[1])
            if binding is not None and binding.table is not None and not binding.reassigned
            else None
        )

    def table_escapes(self) -> None:
        """Invalidate tables passed to unknown writers; keep known library reads."""
        for function, _ in self.functions.values():
            table = self.method_tables.get(function.id)
            name = function.child_by_field_name("name")
            if (
                table is not None
                and name is not None
                and name.type == "method_index_expression"
                and self.parameter_written(function, "self", table)
            ):
                table.escaped = True
        for _, node, scope in self.pending:
            callee = node.child_by_field_name("name")
            arguments = node.child_by_field_name("arguments")
            if callee is None or arguments is None:
                continue
            self._call_escapes(callee, arguments, scope, node.start_byte)

    def _call_escapes(self, callee: Node, arguments: Node, scope: _Scope, position: int) -> None:
        callable_binding = scope.lookup(node_text(_unparenthesized(callee)), position)
        if callable_binding is not None and callable_binding.table is not None:
            # A permitted __call metatable may mutate the receiver when used.
            callable_binding.table.escaped = True
        raw = node_text(callee)
        if raw == "setfenv" or (
            raw in {"rawset", "setmetatable"}
            and any(
                node_text(_unparenthesized(arg)) in {"_G", "_ENV"}
                for arg in arguments.named_children
            )
        ):
            self.dofile_changed = True
        member = self.table_member(raw, scope, position)
        for index, argument in enumerate(arguments.named_children):
            argument = _unparenthesized(argument)
            if argument.type != "identifier":
                _escape_tables(argument, scope, position)
                continue
            binding = scope.lookup(node_text(argument), position)
            if binding is None or binding.table is None:
                continue
            if self.readonly_builtin(raw, scope, position):
                continue
            if (
                raw == "setmetatable"
                and self.unshadowed(raw, scope, position)
                and _readonly_metatable(arguments)
            ):
                continue
            if member is not None and member[0] is binding.table:
                definitions = binding.table.methods.get(member[1], [])
                if len(definitions) == 1:
                    function = definitions[0][2]
                    name = self._parameter_at(function, callee, index)
                    if name is not None and not self.parameter_written(
                        function, name, binding.table
                    ):
                        continue
            binding.table.escaped = True

    def _parameter_at(self, function: Node, callee: Node, index: int) -> str | None:
        names = self.function_parameters[function.id]
        if callee.type == "method_index_expression":
            index += 1  # Implicit self.
        return names[index] if index < len(names) else None

    def unshadowed(self, name: str, scope: _Scope, position: int) -> bool:
        return (
            scope.lookup(name, position) is None
            and name not in self.globals
            and name not in self.global_writes
            and "_ENV" not in self.global_writes
            and scope.lookup("_ENV", position) is None
        )

    def readonly_builtin(
        self, name: str, scope: _Scope, position: int, seen: frozenset[int] = frozenset()
    ) -> bool:
        binding = scope.lookup(name, position)
        if binding is not None:
            value = binding.initializer
            return (
                not binding.reassigned
                and value is not None
                and value.type == "identifier"
                and value.id not in seen
                and self.readonly_builtin(
                    node_text(value),
                    self.node_scopes.get(value.id, scope),
                    value.start_byte,
                    seen | {value.id},
                )
            )
        return name in {
            "pairs",
            "ipairs",
            "next",
            "type",
            "tostring",
            "rawequal",
            "rawget",
        } and self.unshadowed(name, scope, position)

    def bound_function(self, callee: Node, scope: _Scope, table: _Table) -> Node | None:
        callee = _unparenthesized(callee)
        raw = node_text(callee)
        target = None
        if callee.type == "identifier":
            resolved = self._identifier_target(raw, scope, callee.start_byte)
            if resolved is not None:
                target = resolved[0]
        elif callee.type in {"dot_index_expression", "method_index_expression"}:
            member = self.table_member(raw, scope, callee.start_byte)
            if member is not None and member[0] is table and member[1] not in table.writes:
                definitions = table.methods.get(member[1], [])
                if len(definitions) == 1:
                    target = definitions[0][0]
        return self.functions[target][0] if target in self.functions else None

    def returns_readonly(self, function: Node) -> bool:
        """Recognize helpers whose explicit results are standard read-only iterators."""
        body = function.child_by_field_name("body")
        if body is None:
            return False
        scope = self.function_scopes[function.id]
        returns = [node for node in _owned_nodes(body) if node.type == "return_statement"]
        return bool(returns) and all(
            (values := first_child_type(node, {"expression_list"})) is not None
            and len(values.named_children) == 1
            and (value := _unparenthesized(values.named_children[0])).type == "identifier"
            and self.readonly_builtin(
                node_text(value), self.node_scopes.get(value.id, scope), value.start_byte
            )
            for node in returns
        )

    def readonly_iterator(self, callee: Node, scope: _Scope, table: _Table) -> bool:
        """An iterator selected by a source-backed local factory is read-only."""
        callee = _unparenthesized(callee)
        if callee.type == "identifier":
            binding = scope.lookup(node_text(callee), callee.start_byte)
            if binding is None or binding.reassigned or binding.initializer is None:
                return False
            callee = _unparenthesized(binding.initializer)
            scope = self.node_scopes.get(callee.id, scope)
        if callee.type != "function_call":
            return False
        selector = callee.child_by_field_name("name")
        factory = self.bound_function(selector, scope, table) if selector is not None else None
        return factory is not None and self.returns_readonly(factory)

    def parameter_written(
        self,
        function: Node,
        name: str,
        table: _Table,
        seen: frozenset[tuple[int, str]] = frozenset(),
    ) -> bool:
        if name == "...":
            # Packing and forwarding varargs needs tuple/alias dataflow.
            return True
        key = (function.id, name)
        if key in seen or len(seen) >= 16:
            return True
        seen = seen | {key}
        body = function.child_by_field_name("body")
        if body is None:
            return False
        if _captured_in_closure(body, name):
            return True
        for node in _owned_nodes(body):
            if _exposes_parameter(node, name):
                return True
            if node.type != "function_call":
                continue
            callee = node.child_by_field_name("name")
            arguments = node.child_by_field_name("arguments")
            if callee is None or arguments is None:
                continue
            if node_text(_receiver_root(callee)) == name:
                return True
            raw = node_text(_unparenthesized(callee))
            scope = self.node_scopes.get(node.id, self.function_scopes[function.id])
            for index, argument in enumerate(arguments.named_children):
                if name not in _value_names(argument):
                    continue
                if node_text(_unparenthesized(argument)) != name:
                    return True
                if self.readonly_builtin(raw, scope, node.start_byte):
                    continue
                target = self.bound_function(callee, scope, table)
                if target is not None:
                    parameter = self._parameter_at(target, callee, index)
                    if parameter is not None and not self.parameter_written(
                        target, parameter, table, seen
                    ):
                        continue
                if not self.readonly_iterator(callee, scope, table):
                    return True
        return False

    def unit(
        self,
        node: Node,
        ident: str,
        name: str,
        kind: NodeKind,
        params: tuple[Parameter, ...],
        body: Node | None,
    ) -> None:
        branches = []
        if body is not None:
            for child in _owned_nodes(body):
                if child.type in _BRANCHES:
                    condition = child.child_by_field_name("condition")
                    branches.append(
                        BranchInfo(
                            make_location(child, self.path),
                            node_text(condition) if condition else child.type,
                        )
                    )
        self.graph.nodes[ident] = CodeUnit(
            id=ident,
            name=name,
            kind=kind,
            location=make_location(node, self.path),
            parameters=params,
            cyclomatic_complexity=compute_complexity(branches),
            branches=tuple(branches),
        )

    def function(
        self,
        node: Node,
        scope: _Scope,
        owner: str,
        raw_name: str | None = None,
        local: bool = False,
        available: int | None = None,
    ) -> Iterator[_Visit]:
        name_node = node.child_by_field_name("name")
        raw = raw_name or (node_text(name_node) if name_node else f"<lambda>@{node.start_byte}")
        normalized = raw.replace(":", ".")
        ident = self.child_id(owner, normalized, node)
        params = _parameters(node, name_node)
        body = node.child_by_field_name("body")
        self.unit(
            node,
            ident,
            normalized.rsplit(".", 1)[-1],
            NodeKind.METHOD if "." in normalized else NodeKind.FUNCTION,
            tuple(params),
            body,
        )
        add_contains_edge(self.graph, owner, ident)
        member = self.table_member(raw, scope, node.start_byte)
        if member is not None:
            self._record_method(node, owner, ident, *member)
        if local:
            scope.add(raw, _Binding(node.start_byte if available is None else available, ident))
        elif name_node is not None and name_node.type == "identifier":
            existing = scope.lookup(raw, node.start_byte)
            if existing is not None:
                self.writes.append((raw, node.start_byte, scope))
            else:
                self.globals.setdefault(raw, []).append(ident)
        elif (
            raw_name is not None
            and "." not in normalized
            and scope.lookup(raw, node.start_byte) is None
        ):
            self.globals.setdefault(raw, []).append(ident)
        child_scope = _Scope(scope)
        for parameter in params:
            child_scope.add(parameter.name, _Binding(node.start_byte))
        self.functions[ident] = (node, child_scope)
        self.function_scopes[node.id] = child_scope
        self.function_parameters[node.id] = [parameter.name for parameter in params]
        if body is not None:
            yield from _children(body, child_scope, ident)

    def _record_method(self, node: Node, owner: str, ident: str, table: _Table, name: str) -> None:
        self.method_tables[node.id] = table
        # Only an unconditional definition at chunk scope establishes a method.
        if owner == self.module:
            parent = node.parent
            while parent is not None and parent.type not in _BRANCHES:
                parent = parent.parent
            if parent is None:
                table.methods.setdefault(name, []).append((ident, node.end_byte, node))
                return
        table.writes.add(name)

    def scan(self, root: Node, scope: _Scope) -> None:
        """Finish each child before its siblings can change the enclosing scope."""
        stack = [_children(root, scope, self.module)]
        while stack:
            visit = next(stack[-1], None)
            if visit is None:
                stack.pop()
            else:
                stack.append(self._visit(*visit))

    def _visit(self, node: Node, scope: _Scope, owner: str) -> Iterator[_Visit]:
        self.node_scopes[node.id] = scope
        if node.type == "return_statement" and owner != self.module:
            # A chunk return exports a module. A nested getter can expose a writable alias.
            values = first_child_type(node, {"expression_list"})
            if values is not None:
                for value in values.named_children:
                    _escape_tables(value, scope, value.start_byte)
        if node.type == "function_declaration":
            local = any(c.type == "local" for c in node.children)
            name = node.child_by_field_name("name")
            if name is not None:
                self._loader_writes(name, owner)
            return self.function(node, scope, owner, local=local)
        if node.type == "function_definition":
            return self.function(node, scope, owner)
        if node.type in {"variable_declaration", "assignment_statement"}:
            return self.assignment(node, scope, owner)
        if node.type == "block":
            return _children(node, _Scope(scope), owner)
        if node.type in {"for_statement", "repeat_statement"}:
            return _loop_children(node, scope, owner)
        if node.type == "function_call":
            caller = f"{self.module}:<chunk>" if owner == self.module else owner
            self.pending.append((caller, node, scope))
        return _children(node, scope, owner)

    def _local_binding(self, value: Node | None, available: int) -> _Binding:
        table = None
        if value is not None and value.type == "table_constructor":
            table = _Table()
        elif (
            self.imports is not None
            and value is not None
            and value.type == "function_call"
            and (callee := value.child_by_field_name("name")) is not None
            and node_text(callee) == "require"
        ):
            table = self.import_tables[value.id] = _Table(require_id=value.id)
        return _Binding(available, table=table, initializer=value)

    def _loader_writes(self, name: Node, owner: str) -> None:
        if _loader_write(name, owner == self.module, "require"):
            self.loader_changed = True
        if _loader_write(name, owner == self.module, "dofile"):
            self.dofile_changed = True

    def _record_write(
        self, name: Node, scope: _Scope, owner: str, position: int, *, is_function: bool
    ) -> None:
        self._loader_writes(name, owner)
        raw = node_text(name)
        if name.type == "identifier":
            self.writes.append((raw, position, scope))
            return
        member = self.table_member(raw, scope, position)
        if member is not None:
            # Function definitions are recorded with their bodies and conditionality.
            if not is_function:
                member[0].writes.add(member[1])
            return
        binding = scope.lookup(node_text(_receiver_root(name)), position)
        if binding is not None and binding.table is not None:
            binding.table.escaped = True

    def assignment(self, node: Node, scope: _Scope, owner: str) -> Iterator[_Visit]:
        local = node.type == "variable_declaration"
        # Locals without initializers still introduce bindings.
        assignment = (first_child_type(node, {"assignment_statement"}) or node) if local else node
        variables = first_child_type(assignment, {"variable_list"})
        expressions = first_child_type(assignment, {"expression_list"})
        names = variables.children_by_field_name("name") if variables else []
        values = expressions.named_children if expressions else []
        handled: set[int] = set()
        for index, name in enumerate(names):
            raw = node_text(name)
            value = values[index] if index < len(values) else None
            is_function = value is not None and value.type == "function_definition"
            is_local = local and name.type == "identifier"
            if not is_local:
                self._record_write(name, scope, owner, node.start_byte, is_function=is_function)
            elif not is_function:
                scope.add(raw, self._local_binding(value, node.end_byte))
            if value is None:
                continue
            if is_function:
                yield from self.function(
                    value, scope, owner, raw, local=is_local, available=node.end_byte
                )
                handled.add(value.id)
                continue
            _escape_tables(value, scope, node.start_byte)
            for key, function in _table_functions(value):
                yield from self.function(function, scope, owner, f"{raw}.{key}")
                handled.add(function.id)
        if expressions is not None:
            for value in _remaining_values(expressions, handled):
                yield value, scope, owner
        # Index expressions on assignment targets can themselves call functions.
        for name in names:
            yield from _children(name, scope, owner)

    def import_node(self, node: Node) -> None:
        if self.loader_changed:
            return
        arguments = node.child_by_field_name("arguments")
        if arguments is None or len(arguments.named_children) != 1:
            return
        string = arguments.named_children[0]
        if string.type != "string":
            return
        content = string.child_by_field_name("content")
        if content is None:
            return
        target = node_text(content)
        provider = _module_target(target) if self.imports is not None else None
        table = self.import_tables.get(node.id)
        if provider is not None and self.imports is not None and table is not None:
            self.import_targets[node.id] = provider
            if table.escaped:
                self.imports.escaped.add(provider)
            self.imports.writes.update(
                (provider, name) for name in table.writes | table.methods.keys()
            )
        if target not in self.graph.dependencies:
            self.graph.dependencies.append(target)
            self.graph.edges.append(
                CodeEdge(
                    self.module,
                    provider or target,
                    EdgeKind.IMPORTS,
                    location=make_location(node, self.path),
                )
            )
