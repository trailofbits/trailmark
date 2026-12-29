"""Recognize Rust runtime launchers from an async function's own attributes."""

from tree_sitter import Node

from trailmark.parsers.rust._contract_names import Names
from trailmark.parsers.rust._contract_syntax import Path, attributes

_LAUNCHERS: dict[Path, str] = {
    (crate,): crate for crate in ("tokio", "async_std", "actix_web", "rocket", "actix_rt")
}
_MAIN = {"main": set(_LAUNCHERS.values())}


def has_async_main_attribute(node: Node | None) -> bool:
    """Require an async function and a visible, unconditional runtime macro."""
    if node is None or node.parent is None:
        return False
    if not any(
        token.type == "async"
        for child in node.named_children
        if child.type == "function_modifiers"
        for token in child.children
    ):
        return False

    source = node.parent.text or b""
    names = Names(source, frameworks=_LAUNCHERS)
    for attr in attributes(node, source):
        if attr.guards:
            continue
        match = names.resolve(node, attr.path, _MAIN, bare="skip")
        if match is not None and match[0] is not None:
            return True
    return False
