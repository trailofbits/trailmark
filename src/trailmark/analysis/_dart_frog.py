"""Identify Dart Frog handlers from their file, declaration and context binding."""

from pathlib import Path

from tree_sitter import Node

from trailmark.analysis._dart_imports import dart_import
from trailmark.analysis._entrypoint_declarations import DeclarationCache
from trailmark.models.nodes import CodeUnit, NodeKind
from trailmark.parsers._common import first_child_by_type, node_text


def _context_visible(root: Node, prefix: str | None) -> bool:
    """Allow a bare context in standalone snippets, respecting explicit imports."""
    imported = False
    found = False
    for node in root.named_children:
        if node.type == "part_of_directive":
            return False
        if node.type in {
            "class_definition",
            "mixin_declaration",
            "enum_declaration",
            "extension_type_declaration",
            "type_alias",
        }:
            kind = "type_identifier" if node.type == "type_alias" else "identifier"
            name = first_child_by_type(node, kind)
            if name is not None and node_text(name) == (prefix or "RequestContext"):
                return False
        if node.type != "import_or_export":
            continue
        binding = dart_import(root, node, "RequestContext")
        if binding is None:
            continue
        imported = True
        if not binding.visible or binding.prefix != prefix:
            continue
        if binding.uri == "package:dart_frog/dart_frog.dart":
            found = True
        elif binding.shown or prefix:
            return False
    return found or (not imported and prefix is None)


def is_dart_frog_handler(declarations: DeclarationCache, unit: CodeUnit, path: str) -> bool:
    """Match the positional argument passed by the generated route table."""
    if unit.kind != NodeKind.FUNCTION or unit.name != "onRequest":
        return False
    file = Path(path)
    if "routes" not in file.parts or file.name == "_middleware.dart":
        return False
    signature = declarations.declaration(unit)
    if signature is None or signature.type != "function_signature":
        return False
    root = signature.parent
    if root is None or root.type != "program":
        return False
    parameters = first_child_by_type(signature, "formal_parameter_list")
    if parameters is None:
        return False
    first = next((n for n in parameters.named_children if not n.is_extra), None)
    if first and first.type == "optional_formal_parameters" and first.children[0].type == "[":
        first = first_child_by_type(first, "formal_parameter")
    if first is None or first.type != "formal_parameter":
        return False
    # A function-typed parameter can have RequestContext as its return type.
    if any(n.type in {"formal_parameter_list", "type_arguments"} for n in first.named_children):
        return False
    names = [node_text(n) for n in first.named_children if n.type == "type_identifier"]
    if len(names) not in {1, 2} or names[-1] != "RequestContext":
        return False
    generics = first_child_by_type(signature, "type_parameters")
    if generics:
        for param in generics.named_children:
            name = first_child_by_type(param, "type_identifier")
            if name and node_text(name) == names[0]:
                return False
    return _context_visible(root, names[0] if len(names) == 2 else None)
