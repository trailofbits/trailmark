"""Filter positional overloads by arity and equivalent provided signatures."""

from __future__ import annotations

import json
from dataclasses import replace

from tree_sitter import Node

from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import Attribute, CodeUnit, NodeKind
from trailmark.parsers._binding_index import lexical_declaration
from trailmark.parsers._common import node_text
from trailmark.parsers.csharp._static_calls import complex_value_binding, link_static_calls

_TYPES = {NodeKind.CLASS, NodeKind.STRUCT, NodeKind.INTERFACE}
_OBJECT_METHODS = {
    "Equals",
    "ReferenceEquals",
    "GetHashCode",
    "GetType",
    "ToString",
    "Finalize",
    "MemberwiseClone",
}


def signature_attributes(node: Node, part: int) -> tuple[Attribute, ...]:
    if (
        node.type != "method_declaration"
        or node.has_error
        or node.child_by_field_name("type_parameters")
        or any(c.type in {"explicit_interface_specifier", "attribute_list"} for c in node.children)
    ):
        return ()
    modifiers = {node_text(c) for c in node.children if c.type == "modifier"}
    if modifiers & {"override", "virtual", "partial", "extern", "abstract"}:
        return ()
    parameters = node.child_by_field_name("parameters")
    if parameters is None or any(
        c.type not in {"(", ")", ",", "parameter", "comment"} for c in parameters.children
    ):
        return ()
    signature = []
    optional_seen = False
    for parameter in parameters.named_children:
        if parameter.type == "comment":
            continue
        name, type_node = (
            parameter.child_by_field_name("name"),
            parameter.child_by_field_name("type"),
        )
        if (
            name is None
            or type_node is None
            or any(
                c.type in {"modifier", "attribute_list", "ref", "out", "in", "params", "this"}
                for c in parameter.children
            )
        ):
            return ()
        optional = any(c.type == "=" for c in parameter.children)
        if optional_seen and not optional:
            return ()
        optional_seen |= optional
        signature.append([node_text(type_node), optional])
    context = node.parent
    while context is not None and context.type not in {"class_declaration", "struct_declaration"}:
        context = context.parent
    if context is None:
        return ()
    inheritable = bool(modifiers & {"public", "protected"}) and not (
        modifiers & {"static", "private", "internal"}
    )
    return (
        (
            "csharp_optional_signature",
            json.dumps({"parameters": signature, "context": part, "inheritable": inheritable}),
        ),
    )


def base_alias_attributes(node: Node) -> tuple[Attribute, ...]:
    """A using alias can redirect an apparently inspected interface base."""
    scope = node.parent
    while scope is not None:
        if scope.type in {
            "compilation_unit",
            "namespace_declaration",
            "file_scoped_namespace_declaration",
        }:
            body = scope.child_by_field_name("body") or scope
            if any(
                c.type == "using_directive" and c.child_by_field_name("name") is not None
                for c in body.named_children
            ):
                return (("csharp_optional_base_alias", True),)
        scope = scope.parent
    return ()


_VALUE_SCOPES = frozenset(
    {
        "class_declaration",
        "struct_declaration",
        "record_declaration",
        "method_declaration",
        "constructor_declaration",
        "local_function_statement",
        "lambda_expression",
        "block",
        "for_statement",
        "using_statement",
        "fixed_statement",
        "switch_statement",
    }
)


def _declared_type(call: Node, argument: Node) -> Attribute | None:
    """Use an explicit field or local type. An out declaration can only block a match."""
    (value,) = argument.named_children
    if value.type != "identifier":
        return None
    name = node_text(value)
    variable = lexical_declaration(
        value,
        name,
        scopes=_VALUE_SCOPES,
        declarations=(("variable_declarator", "name"), ("declaration_expression", "name")),
    )
    if variable is None or variable.parent is None:
        return None
    is_out = variable.type == "declaration_expression"
    declaration = variable if is_out else variable.parent
    if is_out:
        if variable.parent.type != "argument" or not any(
            child.type == "out" for child in variable.parent.children
        ):
            return None
    elif (
        declaration.type != "variable_declaration"
        or declaration.parent is None
        or declaration.parent.type not in {"field_declaration", "local_declaration_statement"}
    ):
        return None
    type_node = declaration.child_by_field_name("type")
    if type_node is None or type_node.type not in {
        "identifier",
        "predefined_type",
        "nullable_type",
    }:
        return None
    spelling = node_text(type_node)
    simple = spelling.removesuffix("?")
    if not simple.isidentifier() or simple in {"var", "dynamic"}:
        return None
    scope = call.parent
    while scope is not None and scope.type != "class_declaration":
        if scope.type in {
            "lambda_expression",
            "anonymous_method_expression",
            "local_function_statement",
        } or scope.child_by_field_name("type_parameters"):
            return None
        scope = scope.parent
    if (
        scope is None
        or scope.child_by_field_name("type_parameters")
        or scope.has_error
        or not scope.start_byte <= declaration.start_byte < scope.end_byte
    ):
        return None
    if is_out:
        return ("csharp_out_type", spelling)
    if complex_value_binding(call, name):
        return None
    return ("csharp_argument_type", spelling)


def argument_attributes(call: Node, *, has_bases: bool = False) -> tuple[Attribute, ...]:
    function, arguments = (
        call.child_by_field_name("function"),
        call.child_by_field_name("arguments"),
    )
    if call.has_error or function is None or function.type != "identifier" or arguments is None:
        return ()
    values = [c for c in arguments.named_children if c.type != "comment"]
    if any(
        value.type != "argument"
        or any(c.type in {":", "ref", "out", "in", "name_colon"} for c in value.children)
        for value in values
    ):
        return ()
    attributes: list[Attribute] = [("csharp_positional_count", len(values))]
    if (
        has_bases
        and len(values) == 1
        and len(values[0].named_children) == 1
        and (hint := _declared_type(call, values[0]))
    ):
        attributes.append(hint)
    return tuple(attributes)


def _competes(method: CodeUnit, target: CodeUnit, count: int) -> bool:
    """A distinct inherited signature may apply, including with omitted defaults."""
    if len(method.parameters) == count:
        return [p.type_ref for p in method.parameters] != [p.type_ref for p in target.parameters]
    raw = dict(method.attributes).get("csharp_optional_signature")
    if not isinstance(raw, str):
        return False
    parameters = json.loads(raw)["parameters"]
    return count < len(parameters) and all(p[1] for p in parameters[count:])


def _unique_base_method(methods: list[CodeUnit], count: int) -> CodeUnit | None:
    """Require exactly one applicable public or protected instance method by arity."""
    matches = []
    for method in methods:
        raw = dict(method.attributes).get("csharp_optional_signature")
        if not isinstance(raw, str):
            return None
        signature = json.loads(raw)
        parameters = signature["parameters"]
        if count <= len(parameters) and all(p[1] for p in parameters[count:]):
            if not signature["inheritable"] or len(parameters) != count:
                return None
            matches.append(method)
    return matches[0] if len(matches) == 1 else None


def resolve_optional_overloads(graph: CodeGraph) -> None:
    owners = {e.target_id: e.source_id for e in graph.edges if e.kind == EdgeKind.CONTAINS}
    classes: dict[str, list[CodeUnit]] = {}
    for edge in graph.edges:
        if edge.kind == EdgeKind.INHERITS and graph.nodes[edge.target_id].kind == NodeKind.CLASS:
            classes.setdefault(edge.source_id, []).append(graph.nodes[edge.target_id])
    paths: dict[str, str] = {}

    def path(key: str) -> str:
        if key not in paths:
            unit = graph.nodes[key]
            parent = owners.get(key, "")
            prefix = (
                path(parent)
                if parent in graph.nodes and graph.nodes[parent].kind != NodeKind.MODULE
                else ""
            )
            paths[key] = ".".join(p for p in (prefix, unit.name) if p)
        return paths[key]

    symbols: dict[str, list[CodeUnit]] = {}
    declarations: dict[tuple[str, str], list[CodeUnit]] = {}
    global_alias = False
    for unit in graph.nodes.values():
        if unit.kind in _TYPES | {NodeKind.NAMESPACE, NodeKind.ENUM}:
            symbols.setdefault(path(unit.id), []).append(unit)
        if unit.kind in {NodeKind.METHOD, NodeKind.FUNCTION}:
            declarations.setdefault((owners.get(unit.id, ""), unit.name), []).append(unit)
        global_alias |= bool(
            json.loads(str(dict(unit.attributes).get("csharp_global_aliases", "[]")))
        )

    def complete_class(owner: str) -> list[CodeUnit]:
        family = symbols.get(path(owner), [])
        if not family or any(
            u.kind not in {NodeKind.CLASS, NodeKind.STRUCT} or u.type_parameters for u in family
        ):
            return []
        if len(family) > 1 and (
            len({u.kind for u in family}) != 1
            or not all(dict(u.attributes).get("csharp_partial") for u in family)
        ):
            return []
        for unit in family:
            if unit.id in classes:
                return []
            namespace_owner = owners.get(unit.id, "")
            while (
                namespace_owner in graph.nodes
                and graph.nodes[namespace_owner].kind != NodeKind.NAMESPACE
            ):
                namespace_owner = owners.get(namespace_owner, "")
            namespace = path(namespace_owner) if namespace_owner in graph.nodes else ""
            bases = json.loads(str(dict(unit.attributes).get("csharp_bases", "[]")))
            if bases and (global_alias or dict(unit.attributes).get("csharp_optional_base_alias")):
                return []
            for base in bases:
                if not all(p.isidentifier() for p in base.split(".")):
                    return []
                # Only directly identifiable interfaces exclude unseen base-class overloads.
                candidates = symbols.get(".".join(p for p in (namespace, base) if p), [])
                if not candidates or any(c.kind != NodeKind.INTERFACE for c in candidates):
                    return []
        return family

    def lookup(scope: str, name: str) -> list[CodeUnit]:
        """Look in the nearest enclosing namespace or type first."""
        while True:
            units = symbols.get(f"{scope}.{name}".lstrip("."), [])
            if units or not scope:
                return units
            scope = scope.rpartition(".")[0]

    def inherited_methods(owner: str, name: str) -> tuple[list[CodeUnit], bool]:
        """Only an unambiguous, inspected first base can supply a new target."""
        unit = graph.nodes[owner]
        attrs = dict(unit.attributes)
        bases = json.loads(str(attrs.get("csharp_bases", "[]")))
        if not bases:
            return [], False
        first = bases[0]
        # Namespace imports can shadow a global class with the same short name.
        candidates = classes.get(owner, [])
        methods = [
            m
            for base in candidates
            for m in declarations.get((base.id, name), [])
            if not dict(m.attributes).get("csharp_private")
        ]
        known = (
            first.isidentifier()
            and len(candidates) == 1
            and not candidates[0].type_parameters
            and not unit.type_parameters
            and len(symbols[path(owner)]) == 1
            and len(declarations.get((owner, name), [])) == 1
            and not global_alias
            and not attrs.get("csharp_optional_base_alias")
        )
        return methods, known

    def matches_parameter(owner: str, argument: object, parameter: str) -> bool:
        if not isinstance(argument, str):
            return False
        if argument == parameter:
            return True
        name = argument.removesuffix("?")
        if name != parameter.removesuffix("?"):
            return False
        # T? and T have the same overload identity only for reference types.
        types = lookup(path(owner), name)
        return len(types) == 1 and types[0].kind == NodeKind.CLASS and not types[0].type_parameters

    def generic_base_may_match(owner: str, argument: object, parameter: str) -> bool:
        """An unseen Base<T> may accept T directly where recursion needs a conversion."""
        if not isinstance(argument, str):
            return False
        value = argument.removesuffix("?")
        expected = parameter.removesuffix("?")
        if expected in {value, "object", "dynamic"}:
            return False
        bases = json.loads(str(dict(graph.nodes[owner].attributes).get("csharp_bases", "[]")))
        if not bases:
            return False
        base, _, generic = bases[0].partition("<")
        if not generic.endswith(">") or generic[:-1].strip().removesuffix("?") != value:
            return False
        scope = path(owner)
        types = lookup(scope, value)
        if not types or lookup(scope.rpartition(".")[0], base.strip()):
            return False
        for unit in types:
            attrs = dict(unit.attributes)
            if (
                unit.kind != NodeKind.CLASS
                or attrs.get("csharp_implicit_to:" + expected)
                or expected in json.loads(str(attrs.get("csharp_bases", "[]")))
            ):
                return False
        return True

    def check_lexical_call(edge: CodeEdge, name: str, count: int) -> CodeEdge | None:
        """Reconsider a lexical match only when the argument count or a base challenges it."""
        target = graph.nodes.get(edge.target_id)
        if target is None or target.kind != NodeKind.METHOD:
            return None
        signature = dict(target.attributes).get("csharp_optional_signature")
        if not isinstance(signature, str):
            return None
        parameters = json.loads(signature)["parameters"]
        impossible = count > len(parameters) or any(not p[1] for p in parameters[count:])
        owner = owners.get(target.id, "")
        methods, known = inherited_methods(owner, name) if owner in graph.nodes else ([], False)
        attrs = dict(edge.attributes)
        competing = any(_competes(m, target, count) for m in methods)
        if (
            not impossible
            and not competing
            and edge.source_id == target.id
            and count == 1
            and owner in graph.nodes
            and not dict(target.attributes).get("csharp_static")
        ):
            argument = attrs.get("csharp_argument_type", attrs.get("csharp_out_type"))
            competing = generic_base_may_match(owner, argument, parameters[0][0])
        if not impossible and not competing:
            return None

        # Preserve the lexical candidate for reconsideration after directory merging.
        attrs["csharp_inherited_original"] = target.id
        selection = None
        if (
            known
            and owner == owners.get(edge.source_id)
            and not dict(target.attributes).get("csharp_static")
            and not dict(graph.nodes[edge.source_id].attributes).get("csharp_static")
        ):
            if impossible:
                selection = _unique_base_method(methods, count)
            elif (
                count == 1
                and graph.nodes[edge.source_id].location.file_path == target.location.file_path
                and matches_parameter(owner, attrs.get("csharp_argument_type"), parameters[0][0])
            ):
                selection = target
        if selection is None:
            attrs["binding_blocked"] = True
        return replace(
            edge,
            target_id=selection.id if selection else f"{target.id}@overload",
            confidence=EdgeConfidence.INFERRED if selection else EdgeConfidence.UNCERTAIN,
            attributes=tuple(attrs.items()),
        )

    edges = []
    for edge in graph.edges:
        attrs = dict(edge.attributes)
        lexical = attrs.pop("csharp_inherited_original", None)
        if isinstance(lexical, str):
            attrs.pop("binding_blocked", None)
            edge = replace(edge, target_id=lexical, attributes=tuple(attrs.items()))
        original = attrs.get("csharp_optional_original")
        if isinstance(original, str):
            # Directory merging can reveal an incomplete family after a per-file selection.
            edge = replace(edge, target_id=original, confidence=EdgeConfidence.UNCERTAIN)
        name, count = attrs.get("bare_name"), attrs.get("csharp_positional_count")
        if (
            edge.kind != EdgeKind.CALLS
            or not isinstance(name, str)
            or not isinstance(count, int)
            or attrs.get("binding_blocked")
        ):
            edges.append(edge)
            continue
        checked = check_lexical_call(edge, name, count)
        if checked is not None:
            edges.append(checked)
            continue
        if name in _OBJECT_METHODS:
            edges.append(edge)
            continue
        owner = edge.source_id
        while owner in graph.nodes:
            if declarations.get((owner, name)) or graph.nodes[owner].kind in _TYPES:
                break
            owner = owners.get(owner, "")
        if owner not in graph.nodes or graph.nodes[owner].kind not in {
            NodeKind.CLASS,
            NodeKind.STRUCT,
        }:
            edges.append(edge)
            continue
        family = complete_class(owner)
        candidates = [m for unit in family for m in declarations.get((unit.id, name), [])]
        # Identical type spellings need the same declaration/import context.
        if len(candidates) < 2 or len({m.location.file_path for m in candidates}) != 1:
            edges.append(edge)
            continue
        original = attrs.setdefault("csharp_optional_original", edge.target_id)
        if not isinstance(original, str):
            edges.append(edge)
            continue
        edge = replace(
            edge,
            target_id=original,
            confidence=EdgeConfidence.UNCERTAIN,
            attributes=tuple(attrs.items()),
        )
        raw = [dict(m.attributes).get("csharp_optional_signature") for m in candidates]
        if any(not isinstance(s, str) for s in raw) or any(m.type_parameters for m in candidates):
            edges.append(edge)
            continue
        parsed = [json.loads(str(s)) for s in raw]
        if len({s["context"] for s in parsed}) != 1:
            edges.append(edge)
            continue
        signatures = [s["parameters"] for s in parsed]
        applicable = [
            (m, s)
            for m, s in zip(candidates, signatures, strict=True)
            if count <= len(s) and all(p[1] for p in s[count:])
        ]
        exact = [(m, s) for m, s in applicable if len(s) == count]
        if (
            len(exact) == 1
            and all([p[0] for p in s[:count]] == [p[0] for p in exact[0][1]] for _, s in applicable)
            and len({bool(dict(m.attributes).get("csharp_static")) for m in candidates}) == 1
        ):
            edge = replace(edge, target_id=exact[0][0].id, confidence=EdgeConfidence.INFERRED)
        edges.append(edge)
    graph.edges[:] = edges


def link_calls(graph: CodeGraph) -> None:
    resolve_optional_overloads(graph)
    link_static_calls(graph)
