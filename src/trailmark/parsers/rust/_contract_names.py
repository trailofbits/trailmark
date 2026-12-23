"""Resolve explicitly imported verification syntax within the current Rust file."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field

from tree_sitter import Node

from trailmark.parsers._common import node_text
from trailmark.parsers.rust._contract_syntax import Path, attributes
from trailmark.parsers.rust._scopes import _use_paths

_FRAMEWORKS: dict[Path, str] = {
    ("kani",): "kani",
    ("hax_lib",): "hax",
    ("hacspec_attributes",): "hacspec_rust",
    ("hacspec_lib",): "hacspec_rust",
    ("hacspec_lib", "prelude"): "hacspec_rust",
    ("prusti_contracts",): "prusti",
    ("anodized",): "anodized",
    **{
        (crate, *suffix): "creusot"
        for crate in ("creusot_std", "creusot_contracts")
        for suffix in ((), ("prelude",), ("macros",), ("invariant",))
    },
}


@dataclass
class _Bindings:
    imports: dict[str, list[Path]] = field(default_factory=dict)
    globs: set[Path] = field(default_factory=set)
    types: set[str] = field(default_factory=set)
    values: set[str] = field(default_factory=set)
    macros: set[str] = field(default_factory=set)
    conditional: set[str] = field(default_factory=set)

    def shadows(self, name: str, node: Node, *, qualified: bool) -> bool:
        # Rust separates attribute and value names, e.g. fn invariant and #[invariant].
        if qualified or node.type == "impl_item":
            return name in self.types
        if node.type == "call_expression":
            return name in self.values
        return node.type == "macro_invocation" and name in self.macros


def _scopes(node: Node) -> Iterator[Node]:
    current = node.parent
    while current is not None:
        if current.type in {"block", "source_file", "declaration_list"}:
            yield current
        # A nested module needs its own imports, even for macros.
        if current.type == "mod_item":
            break
        current = current.parent


def _parent_module(scope: Node) -> Node | None:
    """A super segment leaves a module, regardless of intervening blocks."""
    module = scope.parent
    while module is not None and module.type != "mod_item":
        module = module.parent
    if module is None:
        return None
    return next((outer for outer in _scopes(module) if outer.type != "block"), None)


def _bindings(scope: Node, data: bytes) -> _Bindings:
    result = _Bindings()
    for item in scope.named_children:
        name = item.child_by_field_name("name")
        if item.type in {
            "macro_definition",
            "mod_item",
            "function_item",
            "struct_item",
            "enum_item",
            "union_item",
            "trait_item",
            "type_item",
            "const_item",
            "static_item",
        }:
            if name is not None:
                if item.type == "macro_definition":
                    result.macros.add(node_text(name))
                elif item.type in {"function_item", "const_item", "static_item"}:
                    result.values.add(node_text(name))
                else:
                    result.types.add(node_text(name))
            continue
        if item.type == "use_declaration" and (argument := item.child_by_field_name("argument")):
            entries = _use_paths(argument)
        elif item.type == "extern_crate_declaration" and name is not None:
            entries = iter(
                [((node_text(name),), node_text(item.child_by_field_name("alias") or name))]
            )
        else:
            continue
        conditional = item.has_error or any(
            a.guards or a.path == ("cfg",) for a in attributes(item, data)
        )
        for path, alias in entries:
            if not path or alias == "_":
                continue
            if path[-1] == "self" and len(path) > 1:
                path = path[:-1]
                if alias == "self":
                    alias = path[-1]
            if alias == "*":
                result.globs.add(path[:-1] if path[-1] == "*" else path)
            else:
                result.imports.setdefault(alias, []).append(path)
            if conditional:
                result.conditional.add(alias)
    return result


class Names:
    """A missing framework denotes a candidate. A known unrelated binding is skipped."""

    def __init__(self, source: bytes) -> None:
        self.source = source
        self._bindings: dict[Node, _Bindings] = {}

    def _index(self, scope: Node) -> _Bindings:
        if scope not in self._bindings:
            self._bindings[scope] = _bindings(scope, self.source)
        return self._bindings[scope]

    def _expand(self, scope: Node, path: Path) -> Path:
        """Follow simple crate aliases, including explicit imports from a parent module."""
        seen: set[tuple[Node, str]] = set()
        while path:
            prefix = path[0]
            if prefix == "super":
                parent = _parent_module(scope)
                if parent is None:
                    return ()
                scope, path = parent, path[1:]
                continue
            index = self._index(scope)
            if prefix in index.types or prefix in index.conditional:
                return ()
            imported = index.imports.get(prefix)
            if not imported or imported == [(prefix,)]:
                return path
            if len(imported) != 1 or (scope, prefix) in seen:
                return ()
            seen.add((scope, prefix))
            path = (*imported[0], *path[1:])
        return ()

    def resolve(
        self,
        node: Node,
        path: Path,
        allowed: dict[str, set[str]],
        *,
        hax_context: bool = False,
    ) -> tuple[str | None, str] | None:
        if not path:
            return None
        first, *rest = path
        name = path[-1]
        if not first:
            return self._qualified(path[1:], allowed)
        globs: set[str] = set()
        uncertain = False
        for scope in _scopes(node):
            if first == "super":
                return self._qualified(self._expand(scope, path), allowed)
            bindings = self._index(scope)
            if bindings.shadows(first, node, qualified=bool(rest)):
                return None
            if paths := bindings.imports.get(first):
                matches = {
                    m
                    for imported in paths
                    if (m := self._qualified(self._expand(scope, (*imported, *rest)), allowed))
                }
                if len(paths) == 1 and first not in bindings.conditional:
                    return next(iter(matches), None)
                names = {m[1] for m in matches}
                return (None, names.pop()) if len(names) == 1 else None
            if not rest and name in allowed:
                for glob in bindings.globs:
                    framework = _FRAMEWORKS.get(self._expand(scope, glob))
                    if framework in allowed[name]:
                        globs.add(framework)
                    elif framework is None:
                        uncertain = True
                uncertain |= "*" in bindings.conditional
                if globs:
                    break
        if rest:
            return self._qualified(path, allowed)
        if name not in allowed:
            return None
        if hax_context and "hax" in allowed[name]:
            globs.add("hax")
        if len(globs) == 1 and not uncertain:
            return globs.pop(), name
        return None, name

    @staticmethod
    def _qualified(path: Path, allowed: dict[str, set[str]]) -> tuple[str, str] | None:
        framework = _FRAMEWORKS.get(path[:-1])
        if framework is not None and framework in allowed.get(path[-1], ()):
            return framework, path[-1]
        return None
