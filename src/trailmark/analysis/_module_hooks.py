"""Source evidence for implicit package and module initialization."""

import re
from collections.abc import Mapping

from tree_sitter import Node

from trailmark._erlang_atoms import erlang_atom
from trailmark._paths import lower_suffix
from trailmark.analysis._entrypoint_declarations import DeclarationCache
from trailmark.models.entrypoints import EntrypointEvidence
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, NodeKind
from trailmark.parsers._common import make_location, node_text


def _empty_list(node: Node | None) -> bool:
    return (
        node is not None
        and node.type == "parameter_list"
        and all(c.type == "comment" for c in node.named_children)
    )


def _go_initializer(unit: CodeUnit, declarations: DeclarationCache) -> bool:
    node = declarations.declaration(unit)
    if node is None or node.type != "function_declaration" or node.has_error:
        return False
    name = node.child_by_field_name("name")
    result = node.child_by_field_name("result")
    return (
        node.parent == declarations.syntax_root(unit.location.file_path)
        and make_location(node, unit.location.file_path) == unit.location
        and name is not None
        and node_text(name) == "init"
        and dict(unit.attributes).get("go_package") not in {None, "", "_"}
        and node.child_by_field_name("body") is not None
        and node.child_by_field_name("type_parameters") is None
        and _empty_list(node.child_by_field_name("parameters"))
        and (result is None or _empty_list(result))
    )


def _atom(node: Node | None) -> str | None:
    if node is None or node.type != "atom":
        return None
    raw = node_text(node)
    return raw[1:-1] if raw.startswith("'") else raw


def _on_load_name(attribute: Node) -> str | None:
    value = attribute.child_by_field_name("value")
    while value is not None and value.type == "paren_expr":
        value = value.child_by_field_name("expr")
    if value is None or attribute.has_error:
        return None
    if value.type == "tuple":
        pair = value.children_by_field_name("expr")
        if len(pair) != 2:
            return None
        name, arity = pair
    elif value.type == "binary_op_expr" and any(c.type == "/" for c in value.children):
        name = value.child_by_field_name("lhs")
        arity = value.child_by_field_name("rhs")
    else:
        return None
    # Match zero in decimal or explicit-base integer syntax without parsing large integers.
    if (
        arity is None
        or arity.type != "integer"
        or not re.fullmatch(r"(?:(?:[2-9]|[12][0-9]|3[0-6])#)?0(?:_?0)*", node_text(arity))
    ):
        return None
    return _atom(name)


def _erlang_loader(
    module: CodeUnit, declarations: DeclarationCache, functions: Mapping[tuple[int, int], CodeUnit]
) -> EntrypointEvidence | None:
    path = module.location.file_path
    root = declarations.syntax_root(path)
    if root is None:
        return None
    module_seen = False
    functions_seen = False
    site = None
    for form in root.named_children:
        if form.type == "module_attribute":
            if module_seen or _atom(form.child_by_field_name("name")) is None:
                return None
            module_seen = True
        elif form.type == "fun_decl":
            functions_seen = True
        elif form.type == "wild_attribute":
            label = form.child_by_field_name("name")
            if label and _atom(label.child_by_field_name("name")) == "on_load":
                if not module_seen or functions_seen or site is not None:
                    return None
                site = form
    if site is None:
        return None
    name = _on_load_name(site)
    if name is None:
        return None
    targets: set[str] = set()
    for form in root.named_children:
        if form.type != "fun_decl":
            continue
        clause = form.child_by_field_name("clause")
        if not clause or clause.has_error:
            continue
        identifier = clause.child_by_field_name("name")
        args = clause.child_by_field_name("args")
        if (
            not identifier
            or _atom(identifier) != name
            or not args
            or args.children_by_field_name("args")
        ):
            continue
        point = clause.start_point
        target = functions.get((point.row + 1, point.column))
        if target and target.name == erlang_atom(node_text(identifier)):
            targets.add(target.id)
    node_id = next(iter(targets)) if len(targets) == 1 else None
    return EntrypointEvidence(
        node_id,
        "language",
        "erlang.on_load",
        make_location(site, path),
        source_id=module.id,
        symbol=f"{name}/0",
        binding="resolved" if node_id else "unresolved",
        unresolved=(() if node_id else ("target_selection",))
        + ("build_selection", "module_loading", "runtime_activation"),
    )


def record_module_hooks(
    graph: CodeGraph, declarations: DeclarationCache, owners: Mapping[str, str]
) -> None:
    """Retain source candidates without generating callers or external-input tags."""
    modules = []
    functions: dict[tuple[str, str], dict[tuple[int, int], CodeUnit]] = {}
    for unit in graph.nodes.values():
        loc = unit.location
        suffix = lower_suffix(loc.file_path)
        if unit.kind == NodeKind.MODULE and suffix == ".erl":
            modules.append(unit)
        if unit.kind != NodeKind.FUNCTION or (owner := owners.get(unit.id)) is None:
            continue
        if suffix == ".go" and unit.name == "init" and _go_initializer(unit, declarations):
            graph.add_entrypoint_evidence(
                EntrypointEvidence(
                    unit.id,
                    "language",
                    "go.init",
                    loc,
                    source_id=owner,
                    symbol=unit.name,
                    unresolved=("build_selection", "package_initialization", "runtime_activation"),
                )
            )
        if suffix == ".erl" and dict(unit.attributes).get("erlang_arity") == 0:
            functions.setdefault((owner, loc.file_path), {})[loc.start_line, loc.start_col or 0] = (
                unit
            )
    for module in modules:
        local = functions.get((module.id, module.location.file_path), {})
        if evidence := _erlang_loader(module, declarations, local):
            graph.add_entrypoint_evidence(evidence)
