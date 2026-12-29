"""C linkage and block declarators within Objective-C source."""

from pathlib import Path

from tree_sitter import Node, Parser
from tree_sitter_language_pack import get_language

from trailmark.models.nodes import Attribute, Parameter
from trailmark.parsers._bindings import objc_static_prototype
from trailmark.parsers._c_headers import HeaderSources
from trailmark.parsers._c_signature_macros import signature_attributes, signature_for
from trailmark.parsers._common import first_child_by_type
from trailmark.parsers.c._macros import MacroSignature
from trailmark.parsers.c.parser import _parse_param_declaration, _static


def header_sources(root: str) -> HeaderSources:
    """The Objective-C grammar recognizes both quoted #import and #include paths."""
    return HeaderSources(Path(root), Parser(get_language("objc")))


def function_attributes(
    node: Node, name: str, wrapper: MacroSignature | None
) -> tuple[Attribute, ...]:
    """Keep a static definition local even when a macro or earlier prototype supplies it."""
    signature = signature_for(node)
    attributes = signature_attributes(node)
    if wrapper is not None:
        attributes += (
            ("macro_wrapper", wrapper.wrapper),
            ("source_alias", wrapper.source_alias),
            ("expansion_alias", wrapper.name),
        )
    if (
        _static(node)
        or (wrapper is not None and _static(wrapper.declaration))
        or (signature is not None and signature.internal_linkage)
        or objc_static_prototype(node, name)
    ):
        return (*attributes, ("internal_linkage", True))
    return attributes


def block_parameters(block: Node) -> tuple[Parameter, ...]:
    parameters = first_child_by_type(block, "parameter_list")
    if parameters is None and (result := first_child_by_type(block, "type_name")) is not None:
        # An explicit return type wraps the block signature in a type declarator.
        function = first_child_by_type(result, "abstract_function_declarator")
        if function is not None:
            parameters = function.child_by_field_name("parameters")
    if parameters is None:
        return ()
    return tuple(
        param
        for child in parameters.named_children
        if child.type == "parameter_declaration"
        and (param := _parse_param_declaration(child)) is not None
    )
