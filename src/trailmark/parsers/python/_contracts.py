"""Read explicit hacspec speclib predicates from Python source syntax."""

from __future__ import annotations

from dataclasses import dataclass

from tree_sitter import Node

from trailmark.analysis._python_decorators import expression_bindings
from trailmark.models.annotations import AnnotationKind, ContractScope
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, NodeKind
from trailmark.parsers._binding_index import syntax_nodes
from trailmark.parsers._common import add_contains_edge, make_location, node_text
from trailmark.parsers._contracts import add_contract, order_contracts

_MODULES = {"speclib", "lib.speclib", "hacspec.speclib"}
_ARGUMENTS = {
    "contract": ("t", "pre", "post"),
    "contract3": ("pre", "post"),
    "refine": ("t", "f"),
    "refine_t": ("t", "f"),
}


@dataclass(frozen=True)
class _Site:
    call: Node
    head: Node
    owner: Node
    forms: tuple[str, ...]
    scope: ContractScope | None = None


def _site(call: Node) -> _Site | None:
    head = call.child_by_field_name("function")
    if call.has_error or head is None or head.type not in {"identifier", "attribute"}:
        return None
    # A factory().contract3(...) receiver supplies no static module path.
    receiver = head
    while receiver.type == "attribute":
        if (receiver := receiver.child_by_field_name("object")) is None:
            return None
    if receiver.type != "identifier":
        return None
    inner = call
    while inner.parent is not None and inner.parent.type == "parenthesized_expression":
        inner = inner.parent
    parent = inner.parent
    if parent is None or parent.parent is None:
        return None
    container = parent.parent
    if parent.type == "decorator":
        definition = container.child_by_field_name("definition")
        if definition is not None and definition.type == "function_definition":
            return _Site(call, head, definition, ("contract3",))
    elif parent.type == "assignment" and inner == parent.child_by_field_name("right"):
        if container.type == "expression_statement":
            container = container.parent
        if container is not None and container.type == "module":
            return _Site(call, head, parent, ("refine", "refine_t"), "type")
    elif parent.type == "type":
        return _typed_site(call, head, parent, container)
    return None


def _typed_site(call: Node, head: Node, annotation: Node, container: Node) -> _Site | None:
    """Only direct annotations constrain the enclosing parameter, result or field."""
    refinements = ("refine", "refine_t")
    if container.type == "function_definition":
        if annotation == container.child_by_field_name("return_type"):
            return _Site(call, head, container, ("contract", *refinements), "result")
    elif container.type in {"typed_parameter", "typed_default_parameter"}:
        params = container.parent
        owner = params.parent if params is not None else None
        if owner is not None and owner.type == "function_definition":
            return _Site(call, head, owner, refinements, "parameter")
    elif container.type == "assignment" and annotation == container.child_by_field_name("type"):
        block = container.parent
        if block is not None and block.type == "expression_statement":
            block = block.parent
        owner = block.parent if block is not None else None
        if owner is not None and owner.type == "class_definition":
            return _Site(call, head, owner, refinements, "field")
    return None


def _arguments(call: Node, name: str) -> dict[str, Node] | None:
    """Bind the known parameters without interpreting expansions or executing predicates."""
    args = call.child_by_field_name("arguments")
    if args is None or args.type != "argument_list":
        return None
    formals = _ARGUMENTS[name]
    arguments: dict[str, Node] = {}
    named = False
    for arg in args.named_children:
        if arg.is_extra:
            continue
        if arg.type == "keyword_argument":
            named = True
            key = arg.child_by_field_name("name")
            value = arg.child_by_field_name("value")
            if key is None or value is None:
                return None
            field = node_text(key)
            if field not in formals or field in arguments:
                return None
            arguments[field] = value
        elif (
            named
            or arg.type in {"list_splat", "dictionary_splat"}
            or len(arguments) >= len(formals)
        ):
            return None
        else:
            arguments[formals[len(arguments)]] = arg
    return arguments if len(arguments) == len(formals) else None


def _refined_type(site: _Site, name: str) -> Node | None:
    binding = site.owner.child_by_field_name("left")
    if binding is None:
        return None
    if name == "refine":
        if binding.type not in {"tuple_pattern", "pattern_list", "list_pattern"}:
            return None
        pair = [n for n in binding.named_children if not n.is_extra]
        if len(pair) != 2:
            return None
        binding = pair[0]
    return binding if binding.type == "identifier" and binding.text != b"_" else None


def _type_owner(graph: CodeGraph, module: str, path: str, site: _Site, binding: Node) -> str:
    name = node_text(binding)
    key = f"{module}:{name}#specification"
    if key in graph.nodes:
        key += f"@{site.owner.start_byte}"
    graph.nodes[key] = CodeUnit(
        id=key,
        name=name,
        kind=NodeKind.SPECIFICATION,
        location=make_location(site.owner, path),
        attributes=(("declaration_role", "refinement_type"), ("declaration_only", True)),
    )
    add_contains_edge(graph, module, key)
    return key


def _wildcard(root: Node) -> dict[int, dict[str, str]] | None:
    """Supply known bindings only for a single, unconditional speclib wildcard."""
    stars = syntax_nodes(root, frozenset({"wildcard_import"}))
    if len(stars) != 1 or (statement := stars[0].parent) is None or statement.parent != root:
        return None
    module = statement.child_by_field_name("module_name")
    if module is None or (prefix := node_text(module)) not in _MODULES:
        return None
    return {statement.start_byte: {name: f"{prefix}.{name}" for name in _ARGUMENTS}}


def extract_contracts(root: Node, source: bytes, path: str, module: str, graph: CodeGraph) -> None:
    """Use final callable IDs so repeated definitions retain their individual clauses."""
    if b"contract" not in source and b"refine" not in source:
        return
    sites = [site for call in syntax_nodes(root, frozenset({"call"})) if (site := _site(call))]
    if not sites:
        return
    owners = {
        unit.location: unit.id
        for unit in graph.nodes.values()
        if unit.kind in {NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS}
    }
    bindings = expression_bindings(
        root,
        path,
        [site.head for site in sites],
        star_exports=_wildcard(root),
        track_members=frozenset(_ARGUMENTS),
    )
    for site in sites:
        value = bindings[site.head]
        name = value.method
        if value.binding in {"import_name", "import_module"}:
            if value.path is None or value.path.rpartition(".")[0] not in _MODULES:
                continue
            candidate = False
        elif value.binding in {"unbound", "ambiguous"}:
            possible = {
                member
                for prefix, _, member in (path.rpartition(".") for path in value.possible_imports)
                if prefix in _MODULES and member in site.forms
            }
            if len(possible) == 1:
                name = possible.pop()
            elif possible or (
                site.head.type == "attribute"
                and node_text(site.head).rpartition(".")[0] not in _MODULES
            ):
                continue
            candidate = True
        else:
            continue
        if name is None or name not in site.forms:
            continue
        args = _arguments(site.call, name)
        if args is None:
            continue
        if site.scope == "type":
            binding = _refined_type(site, name)
            if binding is None:
                continue
            owner = module if candidate else _type_owner(graph, module, path, site, binding)
        else:
            owner = owners.get(make_location(site.owner, path))
            if owner is None:
                continue
        for argument, expression in args.items():
            if argument == "t":
                continue
            if argument == "pre" or site.scope == "parameter":
                kind = AnnotationKind.PRECONDITION
            elif argument == "post" or site.scope == "result":
                kind = AnnotationKind.POSTCONDITION
            else:
                kind = AnnotationKind.INVARIANT
            add_contract(
                graph,
                owner,
                expression,
                path,
                kind,
                framework="hacspec_python",
                keyword=name,
                scope=site.scope if argument == "f" else None,
                enclosing=site.call,
                candidate=candidate,
            )
    order_contracts(graph)
