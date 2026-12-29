"""Bind HTTP.jl request and stream handlers in the module that imports them."""

from collections.abc import Iterator

from tree_sitter import Node

from trailmark.parsers._common import node_text
from trailmark.parsers._simple import first_child_type
from trailmark.parsers.julia.parser import _definition, _local_names, _unwrap_signature

_SERVERS = frozenset({"serve", "serve!", "listen", "listen!"})
_SCOPES = frozenset(
    {
        "let_statement",
        "for_statement",
        "while_statement",
        "catch_clause",
        "comprehension_expression",
    }
)
_SKIP = frozenset({"module_definition", "quote_expression", "quote_statement", "macro_definition"})
type _Handlers = Iterator[tuple[Node, Node, str]]


def _imports(statement: Node) -> Iterator[tuple[str, str]]:
    """Return each introduced name and its HTTP module or API, if known."""
    for item in statement.named_children:
        if item.is_extra:
            continue
        selected = item.type == "selected_import"
        parts = [c for c in item.named_children if not c.is_extra] if selected else [item]
        if not parts:
            continue
        prefix = node_text(parts.pop(0)) + "." if selected else ""
        for part in parts:
            name = node_text(part)
            alias = name.rpartition(".")[2]
            if part.type == "import_alias" and part.named_children:
                name = node_text(part.named_children[0])
                alias = node_text(part.named_children[-1])
                if not selected and statement.type == "using_statement":
                    yield alias, ""
                    continue
            path = prefix + name
            if path in {"HTTP", "HTTP.HTTP"}:
                yield alias, "HTTP"
            elif path.startswith("HTTP.") and path[5:] in _SERVERS:
                yield alias, path[5:]
            else:
                yield alias, ""


def _provider(call: Node, imports: dict[str, str]) -> str | None:
    """Resolve a bare imported API or the module in a qualified server call."""
    if not call.named_children:
        return None
    name = call.named_children[0]
    if name.type == "identifier":
        key = node_text(name)
        return key if imports.get(key) in _SERVERS else None
    if name.type == "field_expression":
        receiver = name.child_by_field_name("value")
        if (
            receiver
            and receiver.type == "identifier"
            and node_text(name.named_children[-1]) in _SERVERS
        ):
            key = node_text(receiver)
            if imports.get(key) == "HTTP":
                return key
    return None


def _width(item: Node) -> tuple[int, int]:
    """Lower and upper positional counts, capped at two for a unary call."""
    if item.type in {"assignment", "splat_expression"}:
        return 0, 1
    if item.type in {"typed_expression", "unary_typed_expression"} and item.named_children:
        annotation = item.named_children[-1]
        params = first_child_type(annotation, {"curly_expression"})
        head = annotation.named_children[0] if params else annotation
        if node_text(head) in {"Vararg", "Core.Vararg", "Base.Vararg"}:
            if params and params.named_child_count == 2:
                count = node_text(params.named_children[1]).replace("_", "").lstrip("0")
                if not count:
                    return 0, 0
                if count.isdecimal():
                    width = 1 if count == "1" else 2
                    return width, width
            return 0, 1
    return 1, 1


def _accepts_one(node: Node) -> bool:
    """Check for one positional argument and no mandatory keywords."""
    definition = _definition(node)
    if not definition:
        return False
    if definition.arities is not None:
        return 1 in definition.arities
    if node.type == "assignment":
        left = node.named_children[0]
        node = node.named_children[-1] if left.type == "identifier" else left
    if node.type == "function_definition":
        signature = first_child_type(node, {"signature"})
        if not signature or not signature.named_children:
            return False
        node = signature.named_children[0]
    node, _ = _unwrap_signature(node)
    if node.type == "arrow_function_expression":
        node = node.named_children[0]
        if node.type != "argument_list":
            return True
    if node.type == "call_expression":
        args = first_child_type(node, {"argument_list"})
        if not args:
            return False
        node = args
    required = possible = 0
    keywords = False
    for item in node.children:
        if item.type == ";":
            keywords = True
        if not item.is_named or item.is_extra or item.type == "block":
            continue
        if keywords:
            if item.type not in {"assignment", "splat_expression"}:
                return False
        else:
            lower, upper = _width(item)
            required += lower
            possible += upper
    return required <= 1 <= possible


def _blocks(item: Node, imports: dict[str, str]) -> _Handlers:
    """A do block is the first positional argument. Check its enclosing lexical scope."""
    scopes = [(item, imports)]
    while scopes:
        root, visible = scopes.pop()
        pending = [root]
        nested = []
        found = []
        hidden = set()
        while pending:
            node = pending.pop()
            if node.type in _SKIP:
                continue
            definition = _definition(node)
            if node != root and (definition or node.type in _SCOPES):
                if definition:
                    hidden.add(definition.name)
                nested.append(node)
                continue
            if definition:
                hidden.update(definition.binding_names)
                hidden.add(definition.name)
                if definition.body:
                    pending.append(definition.body)
                continue
            hidden.update(_local_names(node))
            if (
                node.type == "call_expression"
                and (block := first_child_type(node, {"do_clause"}))
                and (name := _provider(node, visible))
                and _accepts_one(block)
            ):
                found.append((name, block, node))
            pending.extend(reversed(node.named_children))
        for name, block, site in found:
            if name not in hidden:
                yield block, site, "HTTP.jl"
        if hidden.intersection(visible):
            visible = {name: provider for name, provider in visible.items() if name not in hidden}
        if visible:
            scopes.extend((child, visible) for child in nested)


def julia_handlers(root: Node) -> _Handlers:
    """Resolve unique preceding local methods at module-level HTTP.jl calls."""
    modules = [root]
    while modules:
        functions: dict[str, Node | None] = {}
        imports: dict[str, str] = {}
        for item in modules.pop().named_children:
            if item.type == "module_definition":
                modules.extend(c for c in item.named_children if c.type == "block")
                continue
            if item.has_error or item.is_extra:
                continue
            if item.type in {"using_statement", "import_statement"}:
                for alias, provider in _imports(item):
                    if (
                        provider
                        and alias not in functions
                        and imports.get(alias, provider) == provider
                    ):
                        imports[alias] = provider
                    else:
                        imports.pop(alias, None)
                        functions[alias] = None
                continue
            if item.type == "const_statement" and item.named_child_count:
                item = item.named_children[0]
            if imports:
                yield from _blocks(item, imports)
            if definition := _definition(item):
                name = definition.name
                functions[name] = item if name not in functions and name not in imports else None
                imports.pop(name, None)
                continue
            for name in _local_names(item):
                functions[name] = None
                imports.pop(name, None)
            if item.type == "assignment" and item.named_child_count >= 2:
                item = item.named_children[-1]
            if not imports or item.type != "call_expression" or not _provider(item, imports):
                continue
            if first_child_type(item, {"do_clause"}):
                continue
            args = first_child_type(item, {"argument_list"})
            first = (
                next(
                    (
                        arg
                        for arg in args.children
                        if not arg.is_extra and (arg.is_named or arg.type == ";")
                    ),
                    None,
                )
                if args
                else None
            )
            if (
                first
                and first.type == "identifier"
                and (target := functions.get(node_text(first)))
                and _accepts_one(target)
            ):
                yield target, item, "HTTP.jl"
