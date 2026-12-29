"""Resolve a named Dart import against literal URIs, prefixes and combinators."""

import re
from dataclasses import dataclass

from tree_sitter import Node

from trailmark.parsers._common import first_child_by_type, node_text


@dataclass(frozen=True)
class DartImport:
    uri: str | None
    prefix: str | None
    visible: bool
    shown: bool


def _legacy_prefix(root: Node) -> bool:
    """Use the first leading language override, otherwise assume modern Dart."""
    for node in root.named_children:
        if node.type == "comment":
            match = re.fullmatch(r"// *@dart *= *([0-9]{1,9})\.([0-9]{1,9}) *\r?", node_text(node))
            if match:
                version = int(match[1]), int(match[2])
                return (2, 12) <= version < (3, 7)
        elif node.type not in {"script_tag", "documentation_comment"}:
            break
    return False


def dart_import(root: Node, directive: Node, symbol: str) -> DartImport | None:
    """Check whether this directive could expose a symbol under its import prefix."""
    library = first_child_by_type(directive, "library_import")
    spec = first_child_by_type(library, "import_specification") if library else None
    if spec is None:
        return None
    uri = first_child_by_type(spec, "configurable_uri")
    literal = re.fullmatch(r"""r?(['"])([^'"]+)\1""", node_text(uri)) if uri else None
    alias = first_child_by_type(spec, "identifier")
    prefix = node_text(alias) if alias else None
    visible = prefix != "_" or _legacy_prefix(root)
    shown = False
    for clause in spec.named_children:
        if clause.type == "combinator":
            show = clause.children[0].type == "show"
            includes = any(node_text(n) == symbol for n in clause.named_children)
            visible &= show == includes
            shown |= show and includes
    return DartImport(literal[2] if literal else None, prefix, visible, shown)
