"""Recognize a Sui publication candidate without assuming every Move package uses Sui."""

import re

from tree_sitter import Node

from trailmark.models._parsing import ContractHook
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import Attribute, NodeKind
from trailmark.parsers._common import first_child_by_type, make_location, node_text
from trailmark.parsers._walk import walk_owned


def _spelling(node: Node) -> str:
    return "".join(
        node_text(token)
        for token in walk_owned(node, named_only=False)
        if not token.child_count and not token.is_extra
    )


def _filtered(node: Node) -> bool:
    """Test and mode-specific declarations may be absent from a published module."""
    previous = node.prev_named_sibling
    while previous and previous.is_extra:
        if previous.type == "annotation":
            for item in previous.named_children:
                for entry in item.named_children:
                    name = entry.child_by_field_name("name")
                    if name and name.text in {b"test", b"test_only", b"mode"}:
                        return True
        previous = previous.prev_named_sibling
    return False


def _ambiguous_alias(body: Node, key: str) -> bool:
    seen = False
    for use in body.named_children:
        if use.type != "use_declaration":
            continue
        for item in walk_owned(use):
            if item.type == "use_module":
                target = first_child_by_type(item, "module_identity")
                name = target.child_by_field_name("module") if target else None
            elif item.type == "use_member":
                name = item.child_by_field_name("member")
            else:
                continue
            name = item.child_by_field_name("alias") or name
            if name and node_text(name) == key:
                if seen or _filtered(use):
                    return True
                seen = True
    return False


def _tx_context(node: Node, body: Node, imports: dict[str, str], modules: dict[str, str]) -> bool:
    if node.type != "ref_type" or not (target := first_child_by_type(node, "apply_type")):
        return False
    raw = _spelling(target)
    key, _, member = raw.partition("::")
    if _ambiguous_alias(body, key):
        return False
    if not member:
        if any(
            child.type in {"struct_definition", "native_struct_definition", "enum_definition"}
            and (name := child.child_by_field_name("name"))
            and node_text(name) == key
            and not _filtered(child)
            for child in body.named_children
        ):
            return False
        # Sui Move 2024 implicitly imports both the module and its TxContext type.
        qualified = imports.get(key, "sui::tx_context::TxContext" if key == "TxContext" else "")
    elif "::" not in member:
        module = modules.get(key, "sui::tx_context" if key == "tx_context" else "")
        qualified = f"{module}::{member}"
    else:
        if key in modules or key in imports:
            return False
        qualified = raw
    return (
        re.fullmatch(r"(?:sui|0x0*2)::tx_context::TxContext", "".join(qualified.split()))
        is not None
    )


def _witness(node: Node) -> bool:
    if node.has_error or node.child_by_field_name("type_parameters"):
        return False
    abilities = [
        item.text
        for group in node.named_children
        if group.type in {"ability_decls", "postfix_ability_decls"}
        for item in group.named_children
        if item.type == "ability"
    ]
    fields = node.child_by_field_name("struct_fields")
    if abilities != [b"drop"] or not fields:
        return False
    # Sui represents an empty witness by a single boolean in bytecode.
    members = [
        member.child_by_field_name("type") or member
        for group in fields.named_children
        for member in group.named_children
        if not member.is_extra
    ]
    return not members or (len(members) == 1 and members[0].text == b"bool")


def collect_sui_initializer(
    body: Node,
    path: str,
    graph: CodeGraph,
    module: str,
    imports: dict[str, str],
    modules: dict[str, str],
) -> None:
    """Keep only a unique private, non-generic implementation with the publication signature."""
    if not body.parent or _filtered(body.parent):
        return
    witness = module.rsplit("::", 1)[-1].upper()
    initializers, witnesses = [], []
    for item in body.named_children:
        if not (name := item.child_by_field_name("name")):
            continue
        if name.text == b"init" and not _filtered(item):
            initializers.append(item)
        elif (
            item.type == "struct_definition" and node_text(name) == witness and not _filtered(item)
        ):
            witnesses.append(item)
    if len(initializers) != 1:
        return
    node = initializers[0]
    result = node.child_by_field_name("return_type")
    name = node.child_by_field_name("name")
    params = node.child_by_field_name("parameters")
    if (
        node.type != "function_definition"
        or node.has_error
        or not name
        or not params
        or node.child_by_field_name("type_parameters")
        or any(child.type in {"modifier", "acquires"} for child in node.children)
        or (result and _spelling(result) != ":()")
    ):
        return
    types = [
        annotation
        for param in walk_owned(params)
        if param.type == "function_parameter" and (annotation := param.child_by_field_name("type"))
    ]
    if len(types) not in {1, 2} or not _tx_context(types[-1], body, imports, modules):
        return
    details: list[Attribute] = [("context", node_text(types[-1]))]
    if len(types) == 2:
        if (
            len(witnesses) != 1
            or not _witness(witnesses[0])
            or _spelling(types[0]) not in {witness, f"Self::{witness}", f"{module}::{witness}"}
        ):
            return
        details.append(("one_time_witness", f"{module}::{witness}"))
    elif witnesses:
        return
    graph._parse_state.contract_hooks[make_location(node, path)] = [
        ContractHook(
            "sui.init",
            NodeKind.FUNCTION,
            make_location(name, path),
            f"{module}::init",
            tuple(details),
        )
    ]
