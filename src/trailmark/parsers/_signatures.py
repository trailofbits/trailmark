"""Build conservative source signature profiles while declaration syntax is available."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from trailmark.models.constraints import ParameterBinding
from trailmark.models.nodes import CodeUnit, NodeKind, Parameter
from trailmark.parsers._common import node_text

if TYPE_CHECKING:
    from tree_sitter import Node


@dataclass(frozen=True)
class BindingRules:
    """Reviewed syntax forms; every extracted formal must match the public unit in order."""

    parameter_types: frozenset[str]
    name_field: str = "name"


_RULES = {
    "c": BindingRules(frozenset({"parameter_declaration"}), "declarator"),
    "go": BindingRules(frozenset({"parameter_declaration"})),
    "rust": BindingRules(frozenset({"parameter"}), "pattern"),
    "java": BindingRules(frozenset({"formal_parameter"})),
    "solidity": BindingRules(frozenset({"parameter"})),
    "javascript": BindingRules(frozenset({"identifier", "assignment_pattern"}), "left"),
    "typescript": BindingRules(frozenset({"required_parameter", "optional_parameter"}), "pattern"),
}

_SOLIDITY_VALUES = frozenset({"int", "uint", "bool", "address", "address payable"}) | {
    f"{prefix}{width}" for prefix in ("int", "uint") for width in range(8, 257, 8)
}


def supports_binding(language: str) -> bool:
    """Return whether a frontend has any reviewed source signature profile."""
    return language in _RULES or language in {"python", "php"}


def _parameter_name(parameter: Node) -> Node | None:
    if parameter.type == "identifier":
        return parameter
    return parameter.child_by_field_name("name") or next(
        (
            child
            for child in parameter.named_children
            if child.type
            in {"identifier", "variable_name", "list_splat_pattern", "dictionary_splat_pattern"}
        ),
        None,
    )


def _parameter_binding(
    parameter: Node, unit: CodeUnit, data: bytes, language: str, *, keyword_only: bool
) -> ParameterBinding | None:
    name = _parameter_name(parameter)
    if name is None:
        return None
    raw_name = data[name.start_byte : name.end_byte].decode().lstrip("*$")
    formal = next((slot for slot in unit.parameters if slot.name == raw_name), None)
    if formal is None:
        return None
    raw = data[parameter.start_byte : parameter.end_byte].lstrip()
    if raw.startswith(b"**"):
        mode = "var_keyword"
    elif raw.startswith(b"*") or parameter.type == "variadic_parameter":
        mode = "var_positional"
    else:
        mode = "keyword_only" if keyword_only else "positional_or_keyword"
    preserving = mode not in {"var_positional", "var_keyword"} and (
        language == "python" or formal.type_ref is None or formal.type_ref.name == "mixed"
    )
    return ParameterBinding(raw_name, mode, preserving)


def _decorated_binding(slot: ParameterBinding) -> ParameterBinding:
    mode = slot.kind if slot.kind in {"var_positional", "var_keyword"} else "unknown"
    return replace(slot, kind=mode, value_preserving=False)


def _keyword_signature(
    node: Node, unit: CodeUnit, data: bytes, language: str
) -> tuple[ParameterBinding, ...] | None:
    parameters = node.child_by_field_name("parameters")
    if parameters is None:
        return None
    slots = []
    keyword_only = False
    decorated = node.parent is not None and node.parent.type == "decorated_definition"
    for parameter in parameters.named_children:
        if parameter.type == "positional_separator":
            slots = [replace(slot, kind="positional_only") for slot in slots]
        elif parameter.type == "keyword_separator":
            keyword_only = True
        elif "comment" in parameter.type:
            continue
        elif (
            slot := _parameter_binding(parameter, unit, data, language, keyword_only=keyword_only)
        ) is not None:
            keyword_only = keyword_only or slot.kind == "var_positional"
            slots.append(_decorated_binding(slot) if decorated else slot)
        else:
            return None
    return (
        tuple(slots)
        if tuple(slot.name for slot in slots) == tuple(slot.name for slot in unit.parameters)
        else None
    )


def _c_parameters(node: Node) -> Node | None:
    declarator = node.child_by_field_name("declarator")
    while declarator is not None and declarator.type != "function_declarator":
        declarator = declarator.child_by_field_name("declarator")
    return declarator.child_by_field_name("parameters") if declarator is not None else None


def _parameter_nodes(node: Node, language: str) -> list[Node] | None:
    if language == "solidity":
        return [child for child in node.named_children if child.type == "parameter"]
    if language == "java" and node.type == "compact_constructor_declaration":
        # The record header declares all the compact constructor's parameters.
        record = node.parent.parent if node.parent else None
        if record is None or record.type != "record_declaration" or record.has_error:
            return None
        node = record
    container = _c_parameters(node) if language == "c" else node.child_by_field_name("parameters")
    if container is None:
        return None
    nodes = [child for child in container.named_children if "comment" not in child.type]
    if language == "c" and len(nodes) == 1 and nodes[0].text == b"void":
        return []
    return nodes


def _formal_names(node: Node, rules: BindingRules, language: str) -> tuple[str, ...] | None:
    if node.type not in rules.parameter_types:
        return None
    if language == "go":
        names = node.children_by_field_name("name")
        return tuple(node_text(child) for child in names) if names else None
    name = node if node.type == "identifier" else node.child_by_field_name(rules.name_field)
    if language == "c":
        while name is not None and name.type != "identifier":
            name = name.child_by_field_name("declarator")
    if name is None or name.type != "identifier":
        return None
    return (node_text(name),)


def _preserving(parameter: Parameter, language: str) -> bool:
    name = parameter.type_ref.name if parameter.type_ref is not None else ""
    if language in {"javascript", "typescript"}:
        return parameter.default is None
    if language == "go":
        return name in {
            "bool",
            "string",
            "byte",
            "rune",
            "int",
            "int8",
            "int16",
            "int32",
            "int64",
            "uint",
            "uint8",
            "uint16",
            "uint32",
            "uint64",
            "uintptr",
        }
    if language == "rust":
        return name in {
            "bool",
            "char",
            "i8",
            "i16",
            "i32",
            "i64",
            "i128",
            "isize",
            "u8",
            "u16",
            "u32",
            "u64",
            "u128",
            "usize",
        }
    if language == "java":
        return name in {"String", "java.lang.String"}
    if language == "solidity":
        return name in _SOLIDITY_VALUES
    return False


def _php_method(unit: CodeUnit) -> bool:
    if unit.kind != NodeKind.METHOD:
        return True
    return dict(unit.attributes).get("php_visibility") == "public" and unit.name.casefold() not in {
        "__call",
        "__callstatic",
    }


def binding_profile(
    node: Node, unit: CodeUnit, data: bytes, language: str
) -> tuple[ParameterBinding, ...] | None:
    """Retain a complete positional signature or leave binding explicitly unknown.

    Profiles describe value transfer only. They do not establish runtime dispatch,
    caller completeness, or that a source tree passes its language's type checker.
    """
    if node.has_error or (language == "python" and unit.kind == NodeKind.METHOD):
        return None
    if language == "php" and not _php_method(unit):
        return None
    if language in {"python", "php"}:
        return _keyword_signature(node, unit, data, language)
    rules = _RULES.get(language)
    nodes = _parameter_nodes(node, language) if rules is not None else None
    if rules is None or nodes is None:
        return None
    names: list[str] = []
    for parameter in nodes:
        parsed = _formal_names(parameter, rules, language)
        if parsed is None:
            return None
        names.extend(parsed)
    if tuple(names) != tuple(parameter.name for parameter in unit.parameters):
        return None
    return tuple(
        ParameterBinding(parameter.name, "positional_only", _preserving(parameter, language))
        for parameter in unit.parameters
    )
