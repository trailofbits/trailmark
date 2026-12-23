"""Bind literal ECMAScript imports without a project-wide name guess."""

from __future__ import annotations

import os
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from tree_sitter import Node, Parser
from tree_sitter_language_pack import get_language

from trailmark.parsers._binding_index import pattern_names
from trailmark.parsers._callable_syntax import (
    anonymous_class_name,
    callable_parent,
    unwrap_callable,
)
from trailmark.parsers._common import node_text, planned_source

_EXPORTS: ContextVar[dict[tuple[Path, str], dict[str, str]] | None] = ContextVar(
    "_ECMASCRIPT_EXPORTS", default=None
)
_DECLARATIONS = frozenset(
    {
        "function_declaration",
        "generator_function_declaration",
        "class_declaration",
        "abstract_class_declaration",
    }
)
_EXPRESSIONS = frozenset({"arrow_function", "function_expression", "generator_function"})


@contextmanager
def import_scope() -> Generator[None]:
    """Share export discovery within one directory parse, including on failure."""
    token = _EXPORTS.set({})
    try:
        yield
    finally:
        _EXPORTS.reset(token)


@dataclass(frozen=True)
class ImportBinding:
    target: str
    type_only: bool


def import_bindings(root: Node, file_path: str, language: str) -> dict[str, ImportBinding]:
    """Index imports once per file and resolve explicit local exports."""
    bindings: dict[str, ImportBinding] = {}
    exports = _EXPORTS.get()
    if exports is None:
        exports = {}
    for statement in root.named_children:
        if statement.type != "import_statement":
            continue
        source = statement.child_by_field_name("source")
        clause = next((n for n in statement.named_children if n.type == "import_clause"), None)
        if source is None or clause is None:
            continue
        specifier = node_text(source)[1:-1]
        type_only = any(n.type == "type" for n in statement.children)
        path = _local_source(specifier, file_path, language)
        selected = planned_source(str(path)) if path is not None else None
        for local, exported, member_type_only in import_names(clause):
            symbol = "$default" if exported == "default" else exported
            target = f"import({specifier!r}):{symbol}"
            if (
                path is not None
                and selected is not None
                and selected[1] in {"javascript", "typescript"}
                and not (type_only or member_type_only)
            ):
                key = (Path(os.path.abspath(path)), selected[1])
                if key not in exports:
                    exports[key] = _local_exports(path, selected[1])
                name = exports[key].get(exported)
                if name is not None:
                    target = f"{selected[0]}:{name}"
            binding = ImportBinding(target, type_only or member_type_only)
            # Duplicate local imports are invalid; retain an unresolved identity.
            if local in bindings:
                binding = ImportBinding(f"import(ambiguous):{local}", False)
            bindings[local] = binding
    return bindings


def import_names(clause: Node) -> list[tuple[str, str, bool]]:
    """Return local names, exported names and inline type-only flags for a clause."""
    result = []
    for child in clause.named_children:
        if child.type == "named_imports":
            for member in child.named_children:
                if member.type != "import_specifier":
                    continue
                name = member.child_by_field_name("name")
                alias = member.child_by_field_name("alias")
                if name is not None:
                    result.append(
                        (
                            node_text(alias or name),
                            node_text(name),
                            any(n.type == "type" for n in member.children),
                        )
                    )
        elif child.type == "identifier":
            result.append((node_text(child), "default", False))
        elif child.type == "namespace_import":
            name = next((n for n in child.named_children if n.type == "identifier"), None)
            if name is not None:
                result.append((node_text(name), "$namespace", False))
    return result


def string_literal(node: Node) -> str | None:
    node = unwrap_callable(node)
    if node.type not in {"string", "template_string"}:
        return None
    if any(
        child.type in {"template_substitution", "escape_sequence"} for child in node.named_children
    ):
        return None
    return node_text(node)[1:-1]


def object_fields(expression: Node) -> dict[str, Node]:
    """Extract options only when all keys are static and unambiguous."""
    obj = unwrap_callable(expression)
    if obj.type != "object":
        return {}
    fields: dict[str, Node] = {}
    for field in obj.named_children:
        if field.is_extra:
            continue
        if field.type == "shorthand_property_identifier":
            key, value = field, field
        elif field.type == "pair":
            key, value = field.child_by_field_name("key"), field.child_by_field_name("value")
        elif field.type == "method_definition" and not any(
            child.type in {"get", "set"} for child in field.children
        ):
            key, value = field.child_by_field_name("name"), field
        else:
            return {}
        if key is None or value is None:
            return {}
        name = string_literal(key) if key.type == "string" else node_text(key)
        if key.type == "computed_property_name" or not name or name in fields:
            return {}
        fields[name] = value
    return fields


def _local_source(specifier: str, file_path: str, language: str) -> Path | None:
    if not specifier.startswith(".") or "\\" in specifier:
        return None
    path = Path(file_path).parent / specifier
    extensions = (".ts", ".tsx") if language == "typescript" else (".js", ".jsx", ".mjs")
    if path.suffix in {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"}:
        if path.is_file():
            return path
        # TypeScript source commonly spells its eventual JavaScript extension.
        if language == "typescript" and path.suffix in {".js", ".jsx"}:
            return next((p for ext in extensions if (p := path.with_suffix(ext)).is_file()), None)
        return None
    return next(
        (
            p
            for p in [
                *(path.parent / (path.name + ext) for ext in extensions),
                *(path / ("index" + ext) for ext in extensions),
            ]
            if p.is_file()
        ),
        None,
    )


def _initialized_before(root: Node, name: str, before: int) -> bool:
    """A default expression reads its value now. Only functions are hoisted with a body."""
    for statement in root.named_children:
        declaration = statement.child_by_field_name("declaration") or statement
        if declaration.type in _DECLARATIONS:
            identifier = declaration.child_by_field_name("name")
            if identifier is not None and node_text(identifier) == name:
                return declaration.end_byte <= before or declaration.type in {
                    "function_declaration",
                    "generator_function_declaration",
                }
        elif declaration.type in {"variable_declaration", "lexical_declaration"}:
            for item in declaration.named_children:
                identifier = item.child_by_field_name("name")
                if identifier is not None and node_text(identifier) == name:
                    return item.end_byte <= before and item.child_by_field_name("value") is not None
    return False


def _immediately_invoked(expression: Node) -> bool:
    parent = callable_parent(expression)
    if parent is not None and parent.type == "member_expression":
        method = parent.child_by_field_name("property")
        if method is None or node_text(method) not in {"call", "apply"}:
            return False
        expression, parent = parent, callable_parent(parent)
    if parent is None or parent.type not in {"call_expression", "new_expression"}:
        return False
    field = "constructor" if parent.type == "new_expression" else "function"
    callee = parent.child_by_field_name(field)
    return callee is not None and unwrap_callable(callee) == expression


def _reassigned(root: Node, name: str, before: int) -> bool:
    """Reject a default binding overwritten by a module-level assignment."""
    declared = False
    stack = [root]
    while stack:
        node = stack.pop()
        if node.start_byte >= before:
            break
        if node.type in {
            "method_definition",
            "function_declaration",
            "generator_function_declaration",
        }:
            continue
        if node.type in _EXPRESSIONS and not _immediately_invoked(node):
            continue
        if node.type == "variable_declarator":
            variable = node.child_by_field_name("name")
            if variable is not None and name in pattern_names(variable):
                if declared:
                    return True
                declared = True
        if node.type in {
            "assignment_expression",
            "augmented_assignment_expression",
            "for_in_statement",
            "update_expression",
        }:
            kind = node.child_by_field_name("kind")
            left = node.child_by_field_name("left") or node.child_by_field_name("argument")
            if (
                (kind is None or kind.type not in {"let", "const"})
                and left is not None
                and name in pattern_names(unwrap_callable(left))
            ):
                return True
        stack.extend(reversed(node.named_children))
    return False


def _local_exports(path: Path, language: str) -> dict[str, str]:
    grammar = "tsx" if path.suffix == ".tsx" else language
    try:
        root = Parser(get_language(grammar)).parse(path.read_bytes()).root_node
    except OSError:
        return {}
    exports: dict[str, str] = {}
    default_until = root.end_byte
    default_count = 0
    for statement in root.named_children:
        if statement.type != "export_statement":
            continue
        if any(child.type == "type" for child in statement.children):
            continue
        default = any(child.type == "default" for child in statement.children)
        declaration = statement.child_by_field_name("declaration")
        if default and (declaration is None or declaration.type != "function_signature"):
            default_count += 1
        value = statement.child_by_field_name("value")
        if default and value is not None:
            value = unwrap_callable(value)
            if value.type == "identifier":
                # Unlike an export alias, this expression captures the current value.
                default_until = value.start_byte
                if _initialized_before(root, node_text(value), default_until):
                    exports["default"] = node_text(value)
            elif value.type in _EXPRESSIONS:
                # Callable discovery gives a directly exported expression this name.
                exports["default"] = "default"
            elif value.type == "class":
                name = value.child_by_field_name("name")
                exports["default"] = node_text(name) if name else anonymous_class_name(value)
            continue
        if declaration is not None:
            if declaration.type in _DECLARATIONS:
                name = declaration.child_by_field_name("name")
                if name is not None:
                    exports["default" if default else node_text(name)] = node_text(name)
            elif declaration.type in {"lexical_declaration", "variable_declaration"}:
                for declarator in declaration.named_children:
                    name = declarator.child_by_field_name("name")
                    if name is not None and name.type == "identifier":
                        exports[node_text(name)] = node_text(name)
        for clause in statement.named_children:
            if clause.type != "export_clause":
                continue
            for member in clause.named_children:
                if member.type != "export_specifier" or any(
                    n.type == "type" for n in member.children
                ):
                    continue
                name = member.child_by_field_name("name")
                alias = member.child_by_field_name("alias")
                if name is not None:
                    exported = node_text(alias or name)
                    if exported == "default":
                        default_count += 1
                    if statement.child_by_field_name("source") is None:
                        exports[exported] = node_text(name)
    target = exports.get("default")
    if target and (
        default_count != 1 or target != "default" and _reassigned(root, target, default_until)
    ):
        del exports["default"]
    return exports
