"""Check Dart's main signature using the original formal parameters."""

from collections import deque

from tree_sitter import Node

from trailmark.parsers._common import first_child_by_type, node_text


def _type_path(node: Node) -> list[str] | None:
    """Read a chain of single-argument types, ignoring comments and nullable suffixes."""
    path = []
    while True:
        children = node.named_children
        if node.type == "type_alias":
            equals = first_child_by_type(node, "=")
            if equals is None:
                return None
            children = [c for c in children if c.start_byte >= equals.end_byte]
        if any(
            c.type
            in {
                "function_type",
                "record_type",
                "formal_parameter_list",
                "final_builtin",
                "inferred_type",
            }
            for c in children
        ):
            return None
        names = [node_text(c) for c in children if c.type in {"type_identifier", "void_type"}]
        if not names:
            return [] if node.type == "formal_parameter" else None
        path.append(".".join(names))
        nested = first_child_by_type(node, "type_arguments")
        if nested is None:
            return path
        if any(c.type == "," for c in nested.children):
            return None
        node = nested


def _alias(node: Node) -> list[str] | None:
    """Resolve direct aliases and a single forwarded type argument."""
    path = _type_path(node)
    params = first_child_by_type(node, "type_parameters")
    if params is None:
        return path
    formal = [c for c in params.named_children if c.type == "type_parameter"]
    if not path or len(formal) != 1 or path[-1] != node_text(formal[0]):
        return None
    return path[:-1]


def _names(root: Node, signature: Node) -> tuple[dict[str, list[str] | None], dict[str, str]]:
    aliases: dict[str, list[str] | None] = {}
    prefixes = {}
    for child in root.named_children:
        if child.type == "type_alias":
            if name := first_child_by_type(child, "type_identifier"):
                aliases[node_text(name)] = _alias(child)
        elif child.type in {"class_definition", "enum_declaration", "mixin_declaration"}:
            if name := child.child_by_field_name("name"):
                aliases[node_text(name)] = None
        elif child.type == "import_or_export":
            library = first_child_by_type(child, "library_import")
            spec = first_child_by_type(library, "import_specification") if library else None
            if spec:
                uri = first_child_by_type(spec, "configurable_uri")
                prefix = first_child_by_type(spec, "identifier")
                if uri and prefix:
                    prefixes[node_text(prefix)] = node_text(uri).strip("'\"")
    generic = first_child_by_type(signature, "type_parameters")
    if generic:
        for parameter in generic.named_children:
            if name := first_child_by_type(parameter, "type_identifier"):
                aliases[node_text(name)] = None
    return aliases, prefixes


def _accepts_arguments(parameter: Node, root: Node, signature: Node) -> bool:
    """Can List<String> be passed to this positional parameter?"""
    path = _type_path(parameter)
    if path is None:
        return False
    if not path:
        return True  # Untyped parameter.
    aliases, prefixes = _names(root, signature)

    # The outer value is a list. After List or Iterable, compare its element
    # against String and String's interfaces. A raw generic accepts dynamic.
    element = False
    pending = deque(path)
    seen = set()
    while pending:
        item = pending.popleft()
        if item in aliases:
            expansion = aliases[item]
            if expansion is None or item in seen:
                return False
            seen.add(item)
            pending.extendleft(reversed(expansion))
            continue
        prefix, dot, name = item.rpartition(".")
        if dot and prefixes.get(prefix) != ("dart:async" if name == "FutureOr" else "dart:core"):
            return False
        if name in {"Object", "dynamic", "void"} or (element and name in {"String", "Pattern"}):
            return not pending
        if name == "FutureOr" or (element and name == "Comparable"):
            continue
        if element or name not in {"List", "Iterable"}:
            return False
        element = True
    return True


def dart_main(declaration: Node | None) -> bool:
    """Accept supported top-level functions without required named arguments."""
    if declaration is None or declaration.type != "function_signature":
        return False
    root = declaration.parent
    params = first_child_by_type(declaration, "formal_parameter_list")
    if root is None or root.type != "program" or params is None or params.has_error:
        return False
    positional = [c for c in params.named_children if c.type == "formal_parameter"]
    if len(positional) > 2:
        return False
    optional = first_child_by_type(params, "optional_formal_parameters")
    if optional:
        if any(c.type == "required" for c in optional.children):
            return False
        if optional.children[0].type == "[":
            positional.extend(c for c in optional.named_children if c.type == "formal_parameter")
    return not positional or _accepts_arguments(positional[0], root, declaration)
