"""File-local evidence for Servant server declarations and Yesod routes."""

import re

from tree_sitter import Node

from trailmark.parsers._common import node_text

_VERB_HANDLER = re.compile(r"(?:get|post|put|patch|delete|head|options)[A-Z]\w*R")
_SERVANT = {"Servant", "Servant.Server", "Servant.Server.Internal"}
_YESOD = {"Yesod", "Yesod.Core"}


def _listed(names: Node) -> set[str]:
    result = set()
    for item in names.named_children:
        name = item.child_by_field_name("type") or item.child_by_field_name("variable")
        if name is None:
            continue
        result.add(node_text(name))
        # ServerT is an associated type of HasServer.
        members = item.child_by_field_name("children")
        if (
            node_text(name) == "HasServer"
            and members
            and any(node_text(member) in {"..", "ServerT"} for member in members.named_children)
        ):
            result.add("ServerT")
    return result


def _bindings(imports: Node) -> tuple[set[str], dict[str, int], set[str]]:
    modules = set()
    servers = {}
    routes = set()
    for item in imports.named_children:
        module = item.child_by_field_name("module")
        if module is None:
            continue
        provider = node_text(module)
        modules.add(provider)
        if provider not in _SERVANT and provider not in _YESOD:
            continue
        prefixes = [node_text(item.child_by_field_name("alias") or module) + "."]
        flags = {c.type for c in item.children}
        if "qualified" not in flags:
            prefixes.append("")
        names = item.child_by_field_name("names")
        listed = _listed(names) if names else set()
        exposed = {"Server", "ServerT"} if provider in _SERVANT else {"mkYesod", "parseRoutes"}
        if names:
            exposed = exposed - listed if "hiding" in flags else exposed & listed
        for name in exposed:
            for prefix in prefixes:
                if provider in _SERVANT:
                    servers[prefix + name] = 1 if name == "Server" else 2
                else:
                    routes.add(prefix + name)
    return modules, servers, routes


def _result(node: Node | None) -> tuple[str, int]:
    """Follow result arrows, never arrows in arguments or inside the API."""
    arity = 0
    while node:
        if node.type == "parens" or (not arity and node.type in {"forall", "context"}):
            node = node.child_by_field_name("type")
        elif not arity and node.type == "function":
            node = node.child_by_field_name("result")
        elif node.type == "apply":
            arity += 1
            node = node.child_by_field_name("constructor")
        else:
            break
    return node_text(node) if node else "", arity


def _route_table(splices: list[Node], routes: set[str]) -> set[str] | None:
    """Use a single flat mkYesod table only when the entire table is understood."""
    if len(splices) != 1:
        return None
    splice = splices[0].named_child(0)
    if splice.type != "apply":
        return None
    call = splice.child_by_field_name("function")
    quote = splice.child_by_field_name("argument")
    if not quote:
        return None
    function = call.child_by_field_name("function") if call else None
    quoter = quote.child_by_field_name("quoter")
    body = quote.child_by_field_name("body")
    if not function or not quoter or not body:
        return None
    if node_text(function) not in routes or not node_text(function).endswith("mkYesod"):
        return None
    if node_text(quoter) not in routes or not node_text(quoter).endswith("parseRoutes"):
        return None

    handlers = set()
    for line in node_text(body).splitlines():
        fields = re.split(r"(?:^|\s)--", line, maxsplit=1)[0].split()
        if not fields:
            continue
        if (
            len(fields) < 2
            or not fields[0].startswith("/")
            or not re.fullmatch(r"[A-Z]\w*", fields[1])
        ):
            return None
        methods = fields[2:]
        if any(not re.fullmatch("[A-Z]+", method) for method in methods):
            return None
        # No methods means Yesod generates a verb-independent handler.
        handlers.update(method.lower() + fields[1] for method in methods or ["handle"])
    return handlers


def haskell_handlers(root: Node) -> dict[str, str]:
    """Index only top-level declarations and their own signatures."""
    imports = root.child_by_field_name("imports")
    declarations = root.child_by_field_name("declarations")
    if not imports or not declarations:
        return {}
    modules, servers, routes = _bindings(imports)
    yesod = any(m == "Yesod" or m.startswith("Yesod.") for m in modules)
    scaffold = "Import" in modules and any(
        header.type == "header"
        and (module := header.child_by_field_name("module")) is not None
        and node_text(module).startswith("Handler.")
        for header in root.named_children
    )
    functions = set()
    splices = []
    signatures = {}
    for child in declarations.named_children:
        name = child.child_by_field_name("name")
        if child.type == "signature":
            signature = _result(child.child_by_field_name("type"))
            if name:
                signatures[node_text(name)] = signature
            group = child.child_by_field_name("names")
            if group:
                for variable in group.children_by_field_name("name"):
                    signatures[node_text(variable)] = signature
        elif child.type == "top_splice":
            splices.append(child)
        elif name and child.type in {"function", "bind"}:
            functions.add(node_text(name))
        elif name:
            servers.pop(node_text(name), None)

    handlers = _route_table(splices, routes - functions)
    result = {}
    for function in functions:
        head, arity = signatures.get(function, ("", 0))
        if handlers is not None:
            is_handler = function in handlers
        else:
            is_handler = _VERB_HANDLER.fullmatch(function) and (
                yesod or (scaffold and head == "Handler" and arity == 1)
            )
        if is_handler:
            result[function] = "Yesod route handler"
        elif servers.get(head) == arity:
            result[function] = "Servant server declaration"
    return result
