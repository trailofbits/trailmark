"""Select source declarations for the Kotlin/JVM runner's static string-array main."""

from collections import defaultdict
from typing import Literal

from tree_sitter import Node

from trailmark._paths import lower_suffix
from trailmark.analysis._entrypoint_declarations import DeclarationCache
from trailmark.models.nodes import CodeUnit
from trailmark.parsers._common import first_child_by_type, node_text

_STRING = {"String", "kotlin.String", "java.lang.String"}
_ARRAY = "Array<String>"


def _classifier(node: Node, names: dict[str, str | None]) -> tuple[str | None, Node | None]:
    """Read a named type in a parameter, receiver, projection or file alias."""
    container = first_child_by_type(node, "nullable_type") or node
    user = first_child_by_type(container, "user_type")
    if user is None:
        return None, None
    name = ".".join(node_text(c) for c in user.named_children if c.type == "type_identifier")
    return names.get(name, name), first_child_by_type(user, "type_arguments")


def _type(node: Node, names: dict[str, str | None]) -> str | None:
    outer, arguments = _classifier(node, names)
    if arguments is None:
        return outer
    projections = [n for n in arguments.named_children if n.type == "type_projection"]
    if outer not in {"Array", "kotlin.Array"} or len(projections) != 1:
        return None
    projection = projections[0]
    modifiers = first_child_by_type(projection, "type_projection_modifiers")
    if modifiers and node_text(modifiers) != "out":
        return None
    name, nested = _classifier(projection, names)
    return _ARRAY if name in _STRING and nested is None else None


def _file_names(declarations: DeclarationCache, path: str) -> dict[str, str | None]:
    names = dict(declarations.jvm_imports(path))
    root = declarations.syntax_root(path)
    if root is None:
        return names
    aliases: dict[str, Node] = {}
    for child in root.named_children:
        if child.type not in {"class_declaration", "object_declaration", "type_alias"}:
            continue
        if name := first_child_by_type(child, "type_identifier"):
            names[node_text(name)] = None
            if child.type == "type_alias":
                aliases[node_text(name)] = child
    # A later class named String also shadows the implicit import inside an alias.
    names.update({name: _type(node, names) for name, node in aliases.items()})
    return names


def _annotations(
    declarations: DeclarationCache, unit: CodeUnit, names: dict[str, str | None]
) -> dict[str, str]:
    markers = {}
    for marker in declarations.decorators(unit):
        label, _, arguments = marker.removeprefix("@").partition("(")
        if name := names.get(label.strip(), label.strip()):
            markers[name.removeprefix("kotlin.jvm.")] = arguments.removesuffix(")").strip()
    return markers


def _defaulted(value: Node) -> bool:
    following = value.next_sibling
    while following and following.is_extra:
        following = following.next_sibling
    return following is not None and following.type == "="


def _arguments(
    declaration: Node, names: dict[str, str | None], annotations: dict[str, str]
) -> Literal["array", "empty"] | None:
    """Match a single JVM string array, accounting for receivers and generated overloads."""
    params = first_child_by_type(declaration, "function_value_parameters")
    if params is None or params.has_error:
        return None
    values = [c for c in params.named_children if c.type == "parameter"]
    receiver = declaration.child_by_field_name("receiver")
    if receiver is not None:
        values.insert(0, receiver)
    if not values:
        return "empty"
    if "JvmOverloads" in annotations:
        # The compiler omits defaulted parameters from right to left.
        values = [v for v in values if not _defaulted(v)] or values[:1]
    if len(values) != 1:
        return None
    if generics := first_child_by_type(declaration, "type_parameters"):
        names = names | {
            node_text(name): _type(parameter, names)
            for parameter in generics.named_children
            if (name := first_child_by_type(parameter, "type_identifier"))
        }
    shape = _type(values[0], names)
    modifiers = values[0].prev_named_sibling
    while modifiers and modifiers.is_extra:
        modifiers = modifiers.prev_named_sibling
    variadic = (
        modifiers
        and modifiers.type == "parameter_modifiers"
        and any(c.text == b"vararg" for c in modifiers.named_children)
    )
    matches = shape in _STRING if variadic else shape == _ARRAY
    return "array" if matches else None


def _bridge(unit: CodeUnit, declaration: Node) -> bool:
    """Kotlin generates an array bridge for non-generic, Unit-returning file mains."""
    if first_child_by_type(declaration, "type_parameters") is not None:
        return False
    if unit.return_type:
        return unit.return_type.name in {"Unit", "kotlin.Unit"}
    body = first_child_by_type(declaration, "function_body")
    # Block bodies imply Unit. Leave unknown expression result types to the compiler.
    return body is not None and not any(c.type.endswith("_literal") for c in body.named_children)


def _static_owner(body: Node) -> bool:
    """A companion's static method belongs to its surrounding class."""
    owner = body.parent
    if owner is None or owner.type not in {"object_declaration", "companion_object"}:
        return False
    if owner.type == "companion_object":
        owner = owner.parent.parent if owner.parent else None
        if owner is None:
            return False
    modifiers = first_child_by_type(owner, "modifiers")
    return modifiers is None or all(c.text != b"private" for c in modifiers.named_children)


def kotlin_mains(declarations: DeclarationCache, candidates: list[CodeUnit]) -> set[str]:
    """Prefer a declared array signature over a generated bridge in the same file."""
    files: dict[str, list[CodeUnit]] = defaultdict(list)
    for unit in candidates:
        path = unit.location.file_path
        if lower_suffix(path) == ".kt":
            files[path].append(unit)

    selected: set[str] = set()
    for path, units in files.items():
        names = _file_names(declarations, path)
        bridges = set()
        has_array = False
        for unit in units:
            node = declarations.declaration(unit)
            if node is None or node.type != "function_declaration" or node.parent is None:
                continue
            annotations = _annotations(declarations, unit, names)
            arguments = _arguments(node, names, annotations)
            if arguments is None:
                continue
            modifiers = first_child_by_type(node, "modifiers")
            suspend = modifiers and any(c.text == b"suspend" for c in modifiers.named_children)
            top = node.parent.type == "source_file"
            if arguments == "empty" or suspend:
                if top and _bridge(unit, node):
                    if arguments == "array":
                        selected.add(unit.id)
                        has_array = True
                    else:
                        bridges.add(unit.id)
                continue
            if (
                "JvmName" in annotations
                and annotations["JvmName"].rpartition("=")[-1].strip() != '"main"'
            ):
                continue
            visibility = dict(unit.attributes).get("kotlin_visibility")
            if top:
                has_array = True
                if visibility != "private":
                    selected.add(unit.id)
                continue
            if (
                "JvmStatic" in annotations
                and _static_owner(node.parent)
                and (
                    visibility in {None, "public"}
                    or (visibility == "internal" and "JvmName" in annotations)
                )
            ):
                selected.add(unit.id)
        if not has_array:
            selected.update(bridges)
    return selected
