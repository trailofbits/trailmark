"""Call-site syntax context for C extraction and callback binding."""

from tree_sitter import Node

from trailmark.parsers._binding_index import inside_error, lexical_declaration
from trailmark.parsers._callable_syntax import unwrap_callable
from trailmark.parsers._common import node_text

_ORDINARY_SCOPES = frozenset(
    {"translation_unit", "function_definition", "compound_statement", "for_statement"}
)
_ORDINARY_DECLARATIONS = (
    ("type_definition", "declarator"),
    ("declaration", "declarator"),
    ("init_declarator", "declarator"),
    ("function_definition", "declarator"),
    ("enumerator", "name"),
)


def typedef_cast(function: Node, site: Node, parameters: frozenset[str]) -> bool:
    """Recognize a C typedef cast parsed as a parenthesized call."""
    if function.type != "parenthesized_expression":
        return False
    name = unwrap_callable(function)
    if name.type != "identifier" or not name.text or syntax_error_context(site):
        return False
    spelling = name.text.decode(errors="replace")
    if spelling in parameters:
        return False
    declaration = ordinary_declaration(site, spelling)
    return declaration is not None and declaration.type == "type_definition"


def ordinary_declaration(site: Node, name: str) -> Node | None:
    """Find the closest visible binding in the ordinary identifier namespace."""
    return lexical_declaration(
        site, name, scopes=_ORDINARY_SCOPES, declarations=_ORDINARY_DECLARATIONS
    )


def grouped_identifier(site: Node) -> str | None:
    """Do not promote a computed designator or a possible typedef cast."""
    function = site.child_by_field_name("function")
    if (
        function is None
        or function.type != "parenthesized_expression"
        or syntax_error_context(site)
    ):
        return None
    inner = unwrap_callable(function)
    if inner.type != "identifier" or typedef_cast(function, site, frozenset()):
        return None
    return node_text(inner)


def syntax_error_context(node: Node) -> bool:
    """Check the call itself and enclosing ERROR nodes, not sibling statements."""
    if node.has_error:
        return True
    indexed = inside_error(node)
    if indexed is not None:
        return indexed
    parent = node.parent
    while parent is not None:
        if parent.type == "ERROR":
            return True
        parent = parent.parent
    return False
