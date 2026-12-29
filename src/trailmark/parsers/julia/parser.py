"""Julia declarations and syntax-based call graphs without dispatch inference."""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path

from tree_sitter import Node, Parser
from tree_sitter_language_pack import get_language

from trailmark.models.diagnostics import ParseDiagnostic
from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import Attribute, BranchInfo, CodeUnit, NodeKind, Parameter, TypeRef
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
from trailmark.parsers.julia._types import TypeHead, receiver_application, type_head

_LOG = logging.getLogger(__name__)
_DYNAMIC_CALLS = frozenset(
    {"include", "Base.include", "include_string", "eval", "Base.eval", "Core.eval"}
)
_CONTAINERS = {
    "module_definition": NodeKind.NAMESPACE,
    "struct_definition": NodeKind.STRUCT,
    "abstract_definition": NodeKind.INTERFACE,
    "primitive_definition": NodeKind.STRUCT,
}
_BRANCHES = {
    "if_statement",
    "elseif_clause",
    "for_statement",
    "while_statement",
    "catch_clause",
    "ternary_expression",
}


@dataclass(frozen=True)
class _Function:
    name: str
    parameters: tuple[Parameter, ...]
    body: Node | None
    defaults: tuple[Node, ...] = ()
    return_type: TypeRef | None = None
    binding_names: tuple[str, ...] = ()
    receiver: Parameter | None = None
    receiver_application: tuple[str, int] | None = None
    arities: range | None = None
    main_marker: Node | None = None


def _positionals(arguments: Node | None) -> list[Node] | None:
    """Count only plain positional lists. Keywords and splats require binding."""
    if arguments is None or any(c.type in {";", "splat_expression"} for c in arguments.children):
        return None
    return [c for c in arguments.named_children if not c.is_extra]


def _method_arities(arguments: Node | None) -> range | None:
    items = _positionals(arguments)
    if items is None or any("Vararg" in node_text(item) for item in items):
        return None
    required = sum(item.type != "assignment" for item in items)
    return range(required, len(items) + 1)


def _positional_count(call: Node) -> int | None:
    if first_child_type(call, {"do_clause"}) is not None:
        return None
    items = _positionals(first_child_type(call, {"argument_list"}))
    if items is None or any(item.type == "assignment" for item in items):
        return None
    return len(items)


def _parameters(
    items: list[Node],
) -> tuple[tuple[Parameter, ...], tuple[Node, ...], tuple[str, ...]]:
    result = []
    defaults = []
    bindings = []
    for item in items:
        default = None
        if item.type == "assignment":
            default = item.named_children[-1]
            defaults.append(default)
            item = item.named_children[0]
        bindings.extend(_bound_names(item))
        variadic = item.type == "splat_expression"
        if variadic and item.named_children:
            item = item.named_children[0]
        annotation = None
        if item.type == "unary_typed_expression" and item.named_children:
            result.append(Parameter("", TypeRef(node_text(item.named_children[0]))))
            continue
        if item.type == "typed_expression" and len(item.named_children) > 1:
            annotation = TypeRef(node_text(item.named_children[-1]))
            item = item.named_children[0]
        result.append(
            Parameter(
                node_text(item) + ("..." if variadic else ""),
                annotation,
                node_text(default) if default is not None else None,
            )
        )
    return tuple(result), tuple(defaults), tuple(bindings)


def _unwrap_signature(signature: Node) -> tuple[Node, TypeRef | None]:
    """Find the declared name under the same wrappers for methods and macros."""
    return_type = None
    while (
        signature.type in {"typed_expression", "where_expression", "parenthesized_expression"}
        and signature.named_children
    ):
        if signature.type == "typed_expression" and len(signature.named_children) > 1:
            return_type = TypeRef(node_text(signature.named_children[-1]))
        signature = signature.named_children[0]
    return signature, return_type


def _definition(node: Node, macro_sites: frozenset[int] = frozenset()) -> _Function | None:
    if node.type == "function_definition":
        return _long_definition(node, macro_sites)
    if node.type == "do_clause":
        body = first_child_type(node, {"block"})
        params, defaults, bindings = _parameters([c for c in node.named_children if c != body])
        return _Function(
            f"<lambda>@{node.start_byte}", params, body, defaults, binding_names=bindings
        )
    if node.type == "arrow_function_expression":
        return _arrow(node, f"<lambda>@{node.start_byte}")
    if node.type != "assignment" or len(node.named_children) < 2:
        return None
    signature, body = node.named_children[0], node.named_children[-1]
    if signature.type == "identifier":
        if body.type == "function_definition":
            definition = _long_definition(body, macro_sites)
            return (
                replace(definition, name=node_text(signature), main_marker=None)
                if definition
                else None
            )
        if body.type == "arrow_function_expression":
            return _arrow(body, node_text(signature))
    return _method(signature, body, node.start_byte, macro_sites)


def _long_definition(node: Node, macro_sites: frozenset[int]) -> _Function | None:
    wrapper = first_child_type(node, {"signature"})
    if wrapper is None or not wrapper.named_children:
        return None
    signature = wrapper.named_children[0]
    body = first_child_type(node, {"block"})
    if signature.type == "argument_list":
        params, defaults, bindings = _parameters(signature.named_children)
        return _Function(
            f"<lambda>@{node.start_byte}", params, body, defaults, binding_names=bindings
        )
    return _method(signature, body, node.start_byte, macro_sites)


def _arrow(node: Node, name: str) -> _Function | None:
    if not node.named_children:
        return None
    arguments = node.named_children[0]
    items = arguments.named_children if arguments.type == "argument_list" else [arguments]
    params, defaults, bindings = _parameters(items)
    return _Function(name, params, node.named_children[-1], defaults, binding_names=bindings)


def _main_marker(node: Node, macro_sites: frozenset[int]) -> Node | None:
    if node.id not in macro_sites:
        return None
    marker = first_child_type(node, {"macro_identifier"})
    if not marker or node_text(marker) != "@main":
        return None
    # Parentheses can also enclose a sequence such as (@main; other).
    parent = node.parent
    while parent and parent.type == "parenthesized_expression":
        if sum(not child.is_extra for child in parent.named_children) != 1:
            return None
        parent = parent.parent
    return marker


def _method(
    signature: Node, body: Node | None, start: int, macro_sites: frozenset[int]
) -> _Function | None:
    if signature.type == "arrow_function_expression":
        return _arrow(signature, f"<lambda>@{start}")
    signature, return_type = _unwrap_signature(signature)
    if (
        signature.type not in {"call_expression", "macrocall_expression"}
        or not signature.named_children
    ):
        return None
    # In (@main)(args) the macro names the callee. In the newer @main(args)
    # shorthand it also carries the parameter list.
    direct_macro = signature.type == "macrocall_expression"
    callee = signature if direct_macro else signature.named_children[0]
    arguments = first_child_type(signature, {"argument_list"})
    items = arguments.named_children if arguments else []
    receiver = None
    receiver_node = callee
    while receiver_node.type == "parenthesized_expression" and receiver_node.named_children:
        receiver_node = receiver_node.named_children[0]
    marker = _main_marker(receiver_node, macro_sites)
    if marker:
        items = [item for item in items if not item.is_extra]
        if direct_macro and not items:
            return None
        if not direct_macro and receiver_node.named_child_count != 1:
            return None
    elif receiver_node.type == "typed_expression" and len(receiver_node.named_children) == 2:
        receiver = Parameter(
            node_text(receiver_node.named_children[0]),
            TypeRef(node_text(receiver_node.named_children[1])),
        )
    elif callee.type not in {"identifier", "operator", "field_expression"}:
        return None
    params, defaults, bindings = _parameters(items)
    if receiver is not None and receiver.type_ref is not None:
        return _Function(
            f"{receiver.type_ref.name}.__call__",
            (receiver, *params),
            body,
            defaults,
            return_type,
            (receiver.name, *bindings),
            receiver,
            receiver_application=receiver_application(receiver_node.named_children[1]),
        )
    return _Function(
        "main" if marker else node_text(callee),
        params,
        body,
        defaults,
        return_type,
        bindings,
        arities=_method_arities(arguments),
        main_marker=marker,
    )


def _macro_name(node: Node) -> str | None:
    signature = first_child_type(node, {"signature"})
    if signature is None or not signature.named_children:
        return None
    head, _ = _unwrap_signature(signature.named_children[0])
    if head.type == "call_expression" and head.named_children:
        head = head.named_children[0]
    return "@" + node_text(head)


def _import_blocks_macros(node: Node, shadowed: set[str]) -> bool:
    """Record selected names. A broad non-Base using may introduce any macro."""
    for imported in node.named_children:
        if imported.type == "selected_import" and imported.named_children:
            base = node_text(imported.named_children[0]) == "Base"
            for child in imported.named_children[1:]:
                if child.type == "import_alias" and child.named_children:
                    child = child.named_children[-1]
                elif base:
                    continue
                if child.type == "macro_identifier":
                    shadowed.add(node_text(child))
        elif node.type == "using_statement" and node_text(imported) != "Base":
            return True
    return False


def _macro_barrier(node: Node) -> bool:
    # Missing separators can split a quoted import into two apparently
    # unrelated expressions. These tokens do not appear in named_children.
    if node.is_error or (node.has_error and any(c.is_missing for c in node.children)):
        return True
    if node.type == "module_definition":
        return bool(node.children) and node.children[0].type == "baremodule"
    if node.type == "assignment" and node.named_children:
        return any(
            name.type == "prefixed_string_literal" and node_text(name).startswith('var"')
            for name in walk_owned(node.named_children[0])
        )
    return (
        node.type == "call_expression"
        and bool(node.named_children)
        and node_text(node.named_children[0]) in _DYNAMIC_CALLS
    )


def _standard_wrapper(node: Node) -> str | None:
    macro = first_child_type(node, {"macro_identifier"})
    if macro is None:
        return None
    name = node_text(macro)
    if name in {"@inbounds", "@main"}:
        return name
    args = first_child_type(node, {"macro_argument_list"})
    if (
        name == "@static"
        and args is not None
        and args.named_child_count == 1
        and args.named_children[0].type == "if_statement"
    ):
        # Keep both conditional branches. _definite prevents either version
        # from becoming an unconditional local target.
        return name
    return None


def _standard_macro_sites(root: Node) -> frozenset[int]:
    """Admit standard wrappers only without inspected macro-binding barriers."""
    sites: dict[int, list[tuple[int, str]]] = defaultdict(list)
    shadowed: dict[int, set[str]] = defaultdict(set)
    blocked = set()
    pending = [(root, root.id, 0)]
    while pending:
        node, scope, depth = pending.pop()
        if node.type in {"quote_expression", "quote_statement"}:
            depth += 1
        elif node.type == "interpolation_expression" and depth:
            depth -= 1
        if depth:
            pending.extend((child, scope, depth) for child in node.named_children)
            continue
        if node.type == "module_definition":
            scope = node.id
        if _macro_barrier(node):
            blocked.add(scope)
        if node.type == "macro_definition":
            if name := _macro_name(node):
                shadowed[scope].add(name)
            continue
        if node.type in {"using_statement", "import_statement"} and _import_blocks_macros(
            node, shadowed[scope]
        ):
            blocked.add(scope)
        if node.type == "macrocall_expression" and (name := _standard_wrapper(node)):
            sites[scope].append((node.id, name))
        pending.extend((child, scope, depth) for child in node.named_children)
    return frozenset(
        site
        for scope, values in sites.items()
        if scope not in blocked
        for site, name in values
        if name not in shadowed[scope]
    )


def _transparent(node: Node, macro_sites: frozenset[int]) -> bool:
    if (
        node.named_children
        and node.named_children[0].type == "field_expression"
        and node_text(node.named_children[0]) == "Base.Experimental.@sync"
    ):
        return True
    macro = first_child_type(node, {"macro_identifier"})
    if not macro:
        return False
    name = node_text(macro)
    # @main is meaningful at a declaration or as a separate marker. Its
    # arguments are never a transparent expression wrapper.
    return name in {"@inline", "@noinline"} or (name != "@main" and node.id in macro_sites)


@dataclass
class _ScopeItems:
    containers: list[Node] = field(default_factory=list)
    definitions: list[tuple[Node, _Function]] = field(default_factory=list)
    expressions: list[Node] = field(default_factory=list)


def _scope_items(roots: list[Node], macro_sites: frozenset[int]) -> _ScopeItems:
    """Classify each owned node once, stopping at nested declarations."""
    items = _ScopeItems()
    stack = [(root, 0) for root in reversed(roots)]
    while stack:
        node, depth = stack.pop()
        if node.type in {"quote_expression", "quote_statement"}:
            depth += 1
        if depth:
            # Only interpolation reaching the outermost quotation runs here.
            if node.type == "interpolation_expression":
                depth -= 1
            stack.extend((child, depth) for child in reversed(node.named_children))
            continue
        if node.type in _CONTAINERS:
            items.containers.append(node)
        elif node.type == "macro_definition":
            continue
        elif (definition := _definition(node, macro_sites)) is not None:
            items.definitions.append((node, definition))
        else:
            items.expressions.append(node)
            if node.type != "macrocall_expression" or _transparent(node, macro_sites):
                stack.extend((child, 0) for child in reversed(node.named_children))
    return items


def _definite(node: Node, roots: list[Node], macro_sites: frozenset[int]) -> bool:
    """Only unconditional definitions can establish a unique local binding."""
    parent = node.parent
    while parent is not None and parent not in roots:
        if parent.type not in {"block", "source_file", "macro_argument_list"} and not (
            parent.type == "macrocall_expression" and _transparent(parent, macro_sites)
        ):
            return False
        parent = parent.parent
    return True


def _module_level(node: Node) -> bool:
    """Conditional branches and begin blocks preserve a module-level binding."""
    parent = node.parent
    while parent is not None and parent.type in {
        "block",
        "compound_statement",
        "if_statement",
        "elseif_clause",
        "else_clause",
        "macro_argument_list",
        "macrocall_expression",
        "const_statement",
        "global_statement",
    }:
        parent = parent.parent
    return parent is not None and parent.type in {"source_file", "module_definition"}


def _bound_names(node: Node) -> Iterator[str]:
    pending = [node]
    while pending:
        name = pending.pop()
        if name.type == "identifier":
            yield node_text(name)
        elif name.type in {"typed_expression", "splat_expression"} and name.named_children:
            pending.append(name.named_children[0])
        elif name.type in {"open_tuple", "tuple_expression", "argument_list"}:
            pending.extend(reversed(name.named_children))


def _local_names(node: Node) -> Iterator[str]:
    if node.type in {"assignment", "compound_assignment_expression"}:
        # Keyword arguments do not introduce local bindings.
        if node.named_children and (node.parent is None or node.parent.type != "argument_list"):
            yield from _bound_names(node.named_children[0])
    elif node.type in {"for_binding", "let_binding"} and node.named_children:
        yield from _bound_names(node.named_children[0])
    elif node.type == "local_statement":
        for child in node.named_children:
            yield from _bound_names(child)
    elif node.type in {"catch_clause", "let_statement"}:
        for child in node.named_children:
            if child.type == "identifier":
                yield node_text(child)


def _include_path(call: Node) -> str | None:
    arguments = first_child_type(call, {"argument_list"})
    if arguments is None or not arguments.named_children:
        return None
    path = arguments.named_children[-1]
    if path.type != "string_literal" or any(
        child.type != "content" or child.named_children for child in path.named_children
    ):
        return None
    return "".join(node_text(child) for child in path.named_children)


class JuliaParser:
    """Parse Julia source without macro expansion or multiple-dispatch guessing."""

    @property
    def language(self) -> str:
        return "julia"

    def __init__(self) -> None:
        self._parser = Parser(get_language("julia"))

    def parse_directory(self, dir_path: str) -> CodeGraph:
        return parse_directory(self.parse_file, "julia", dir_path, (".jl",))

    def parse_file(self, file_path: str) -> CodeGraph:
        root = self._parser.parse(Path(file_path).read_bytes()).root_node
        macro_sites = _standard_macro_sites(root)
        if root.has_error:
            _LOG.warning("Julia syntax errors in %s; graph may be incomplete", file_path)
        module = module_id_from_path(file_path)
        graph = CodeGraph(language=self.language, root_path=file_path)
        add_module_node(root, file_path, module, graph)
        _Extractor(graph, module, macro_sites).extract(root)
        collect_source_evidence(root, file_path, graph)
        return graph


type _Scope = tuple[list[Node], str, str | None]


class _Extractor:
    """Collect a file's declarations and bindings before resolving its calls."""

    def __init__(self, graph: CodeGraph, module: str, macro_sites: frozenset[int]) -> None:
        self.graph = graph
        self.path = graph.root_path
        self.module = module
        self.macro_sites = macro_sites
        self.bindings: dict[tuple[str, str], list[str | None]] = defaultdict(list)
        self.parents: dict[str, str] = {}
        self.types: dict[str, TypeHead] = {}
        self.definition_ends: dict[str, int] = {}
        self.method_arities: dict[str, range] = {}
        self.calls: list[tuple[str, str, Node]] = []
        self.includes: list[tuple[str, str, str, Node]] = []
        self.writes: list[tuple[str, str]] = []
        self.mutated = False

    def extract(self, root: Node) -> None:
        script = self._script(self.module, root)
        # Finish each nested scope before registering its next sibling.
        stack = [self._scope([root], self.module, script)]
        while stack:
            child = next(stack[-1], None)
            if child is None:
                stack.pop()
            else:
                stack.append(self._scope(*child))
        for owner, raw, path, node in self.includes:
            if not self._lookup(owner, raw.split(".", 1)[0]):
                self._dependency(path, node)
        self._apply_closure_writes()
        if not self.mutated and not root.has_error:
            self._link_supertypes()
        self._resolve_calls(root.has_error)

    def _child_id(self, owner: str, name: str) -> str:
        return f"{owner}:{name}" if owner == self.module else f"{owner}.{name}"

    def _script(self, owner: str, node: Node) -> str:
        script = self._child_id(owner, "<script>")
        self.graph.nodes[script] = CodeUnit(
            id=script,
            name="<script>",
            kind=NodeKind.FUNCTION,
            location=make_location(node, self.path),
        )
        add_contains_edge(self.graph, owner, script)
        return script

    def _scope(self, roots: list[Node], owner: str, caller: str | None) -> Iterator[_Scope]:
        items = _scope_items(roots, self.macro_sites)
        for node in items.containers:
            child = self._container(node, owner, roots)
            if child is not None:
                yield child
        counts = Counter(definition.name for _, definition in items.definitions)
        for node, definition in items.definitions:
            ident = self._function(node, definition, owner, roots, counts[definition.name] > 1)
            bodies = list(definition.defaults)
            if definition.body is not None:
                bodies.append(definition.body)
            yield bodies, ident, ident
        self._expressions(items.expressions, owner, caller)

    def _container(self, node: Node, owner: str, roots: list[Node]) -> _Scope | None:
        head = type_head(node)
        if head is None:
            return None
        name = head.name
        ident = self._child_id(owner, name)
        if ident in self.graph.nodes:
            ident += f"@{node.start_byte}"
        self.graph.nodes[ident] = CodeUnit(
            id=ident,
            name=name,
            kind=_CONTAINERS[node.type],
            location=make_location(node, self.path),
        )
        add_contains_edge(self.graph, owner, ident)
        # Julia modules do not inherit the enclosing module's bindings.
        is_module = node.type == "module_definition"
        self.parents[ident] = "" if is_module else owner
        self.bindings[owner, name].append(None)
        if _definite(node, roots, self.macro_sites) and (
            owner == self.module
            or (owner in self.types and self.graph.nodes[owner].kind == NodeKind.NAMESPACE)
        ):
            self.types[ident] = head
        caller = self._script(ident, node) if is_module else None
        block = first_child_type(node, {"block"})
        return ([block], ident, caller) if block is not None else None

    def _link_supertypes(self) -> None:
        """Only earlier abstract types in a visible module can be direct parents."""
        for ident, head in self.types.items():
            if not head.base or not (reference := head.supertype()):
                continue
            path, arity = reference
            owner = self.parents[ident]
            if len(path) > 1 and (owner, path[0]) not in self.bindings:
                if path[0] == "Main":
                    owner = self.module
                    path = path[1:]
                elif owner != self.module and path[0] == self.graph.nodes[owner].name:
                    path = path[1:]
            for index, name in enumerate(path):
                if len(self.bindings.get((owner, name), ())) != 1:
                    break
                target = self._child_id(owner, name)
                parent = self.types.get(target)
                if not parent or parent.declaration.start_byte >= head.declaration.start_byte:
                    break
                if index < len(path) - 1:
                    if parent.declaration.type != "module_definition":
                        break
                    owner = target
                elif (
                    parent.declaration.type == "abstract_definition"
                    and parent.parameters is not None
                    and len(parent.parameters) == arity
                ):
                    self.graph.edges.append(
                        CodeEdge(
                            ident,
                            target,
                            EdgeKind.INHERITS,
                            EdgeConfidence.INFERRED,
                            make_location(head.base, self.path),
                            (("exact_target", True),),
                        )
                    )

    def _function(
        self, node: Node, definition: _Function, owner: str, roots: list[Node], overloaded: bool
    ) -> str:
        ident = self._child_id(owner, definition.name)
        if overloaded or ident in self.graph.nodes:
            ident += f"@{node.start_point.row + 1}_{node.start_point.column}"
        attributes: tuple[Attribute, ...] = ()
        receiver_owner = owner
        if definition.receiver is not None and definition.receiver.type_ref is not None:
            receiver_type = definition.receiver.type_ref.name
            attributes = (("julia_receiver_type", receiver_type),)
            candidate = self._child_id(owner, receiver_type)
            if definition.receiver_application is not None:
                # Keep the written specialization on the method and attach its
                # body to the declaration of the generic type.
                base, arity = definition.receiver_application
                generic = self._child_id(owner, base)
                declared = self.types.get(generic)
                if (
                    declared
                    and declared.parameters
                    and len(declared.parameters) == arity
                    and len(self.bindings[owner, base]) == 1
                ):
                    candidate = generic
            if candidate in self.graph.nodes:
                receiver_owner = candidate
        elif definition.name == "main" and _module_level(node):
            attributes = (("julia_main", True),)
            if definition.main_marker and not overloaded:
                self.graph._parse_state.julia_main_markers[make_location(node, self.path)] = (
                    make_location(definition.main_marker, self.path)
                )
        self.graph.nodes[ident] = CodeUnit(
            id=ident,
            name=definition.name.rsplit(".", 1)[-1],
            kind=NodeKind.METHOD if definition.receiver is not None else NodeKind.FUNCTION,
            location=make_location(node, self.path),
            attributes=attributes,
            parameters=definition.parameters,
            return_type=definition.return_type,
        )
        add_contains_edge(self.graph, receiver_owner, ident)
        self.parents[ident] = owner
        self.definition_ends[ident] = node.end_byte
        if definition.arities is not None:
            self.method_arities[ident] = definition.arities
        if definition.receiver is None and not definition.name.startswith("<lambda>"):
            self.bindings[owner, definition.name].append(ident)
            if not _definite(node, roots, self.macro_sites):
                self.bindings[owner, definition.name].append(None)
        for name in definition.binding_names:
            self.bindings[ident, name].append(None)
        return ident

    def _standalone_main(self, node: Node, owner: str) -> bool:
        """A lone @main can opt in an earlier method in its defining module."""
        marker = _main_marker(node, self.macro_sites)
        if not marker or node.named_child_count != 1:
            return False
        while node.parent and node.parent.type == "parenthesized_expression":
            node = node.parent
        if not _module_level(node):
            return False
        methods = self.bindings.get((owner, "main"), [])
        if len(methods) != 1 or (target := methods[0]) is None:
            return False
        unit = self.graph.nodes[target]
        if (
            not dict(unit.attributes).get("julia_main")
            or self.definition_ends[target] > marker.start_byte
        ):
            return False
        self.graph._parse_state.julia_main_markers.setdefault(
            unit.location, make_location(marker, self.path)
        )
        return True

    def _expressions(self, nodes: list[Node], owner: str, caller: str | None) -> None:
        branches = []
        for node in nodes:
            if node.type == "macrocall_expression" and not _transparent(node, self.macro_sites):
                if not self._standalone_main(node, owner):
                    self._skipped_macro(node)
            elif node.type in {"global_statement", "global_declaration"}:
                self.mutated = True
            elif node.type in {"using_statement", "import_statement"}:
                self._imports(node, owner)
            elif (
                node.type in {"call_expression", "broadcast_call_expression"}
                and node.named_children
            ):
                self._call(node, owner, caller)
            if node.type in _BRANCHES:
                condition = node.child_by_field_name("condition")
                branches.append(
                    BranchInfo(
                        make_location(node, self.path),
                        node_text(condition) if condition else node.type,
                    )
                )
            for name in _local_names(node):
                self.bindings[owner, name].append(None)
                if node.type in {"assignment", "compound_assignment_expression"}:
                    self.writes.append((owner, name))
        if caller is not None:
            self.graph.nodes[caller] = replace(
                self.graph.nodes[caller],
                branches=tuple(branches),
                cyclomatic_complexity=1 + len(branches),
            )

    def _skipped_macro(self, node: Node) -> None:
        self.mutated = True
        self.graph.parse_diagnostics.append(
            ParseDiagnostic(
                "julia",
                "julia",
                make_location(node, self.path),
                "unsupported_syntax",
                "Julia macro expansion skipped",
            )
        )
        _LOG.warning(
            "Julia macro expansion skipped in %s at line %s", self.path, node.start_point.row + 1
        )

    def _dependency(self, name: str, site: Node) -> None:
        if name and name not in self.graph.dependencies:
            self.graph.dependencies.append(name)
            self.graph.edges.append(
                CodeEdge(
                    self.module, name, EdgeKind.IMPORTS, location=make_location(site, self.path)
                )
            )

    def _imports(self, node: Node, owner: str) -> None:
        for imported in node.named_children:
            if imported.type == "selected_import" and imported.named_children:
                self._dependency(node_text(imported.named_children[0]), node)
                for name in imported.named_children[1:]:
                    if name.type == "import_alias":
                        name = name.named_children[-1]
                    self.bindings[owner, node_text(name)].append(None)
            elif imported.type == "import_alias" and imported.named_children:
                self._dependency(node_text(imported.named_children[0]), node)
                self.bindings[owner, node_text(imported.named_children[-1])].append(None)
            else:
                self._dependency(node_text(imported), node)

    def _call(self, node: Node, owner: str, caller: str | None) -> None:
        raw = node_text(node.named_children[0])
        if raw in _DYNAMIC_CALLS:
            self.mutated = True
        if raw in {"include", "Base.include"} and (path := _include_path(node)) is not None:
            self.includes.append((owner, raw, path, node))
        if caller is not None:
            self.calls.append((caller, owner, node))

    def _lookup(self, owner: str, name: str) -> list[str | None]:
        while owner:
            if candidates := self.bindings.get((owner, name)):
                return candidates
            owner = self.parents.get(owner, "")
        return []

    def _apply_closure_writes(self) -> None:
        # Assignment in a closure can replace an enclosing function's local binding.
        for owner, name in self.writes:
            current = self.parents.get(owner, "")
            while current and self.graph.nodes[current].kind == NodeKind.FUNCTION:
                if self.bindings.get((current, name)):
                    self.bindings[current, name].append(None)
                current = self.parents.get(current, "")

    def _target(self, caller: str, owner: str, call: Node, name: str) -> str | None:
        if call.type != "call_expression" or call.named_children[0].type not in {
            "identifier",
            "operator",
        }:
            return None
        candidates = self._lookup(owner, name)
        # Filter incompatible arities without guessing between type overloads.
        # Shadowing, conditional declarations and unknown signatures block this.
        if candidates and all(c in self.method_arities for c in candidates):
            count = _positional_count(call)
            if count is not None:
                candidates = [
                    c for c in candidates if c is not None and count in self.method_arities[c]
                ]
        if len(candidates) != 1 or (target := candidates[0]) is None:
            return None
        if (
            self.graph.nodes[caller].name == "<script>"
            and self.definition_ends[target] > call.start_byte
        ):
            return None
        return target

    def _resolve_calls(self, has_errors: bool) -> None:
        for caller, owner, call in self.calls:
            raw = node_text(call.named_children[0])
            target = None if self.mutated or has_errors else self._target(caller, owner, call, raw)
            self.graph.edges.append(
                CodeEdge(
                    caller,
                    target or f"{caller}.<dynamic>.{raw}",
                    EdgeKind.CALLS,
                    confidence=EdgeConfidence.INFERRED if target else EdgeConfidence.UNCERTAIN,
                    location=make_location(call, self.path),
                )
            )
