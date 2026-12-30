"""Resolve explicitly imported framework syntax in selected Rust modules."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from tree_sitter import Node

from trailmark.parsers._common import node_text
from trailmark.parsers.rust._contract_syntax import Path, attributes
from trailmark.parsers.rust._scopes import _use_paths

if TYPE_CHECKING:
    from trailmark.parsers.rust._modules import RustModules

_FRAMEWORKS: dict[Path, str] = {
    ("kani",): "kani",
    ("kani", "contracts"): "kani",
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
_KANI_CONTRACTS = {
    "requires",
    "ensures",
    "modifies",
    "panics_if",
    "panics_only_if",
    "proof_for_contract",
}
_RELATIVE = {"self", "super", "crate"}
type BareName = Literal["candidate", "skip", "kani"]


def _exports(path: Path, name: str) -> bool:
    # The contracts module omits Kani's runtime calls, proof and loop attributes.
    return path != ("kani", "contracts") or name in _KANI_CONTRACTS


@dataclass
class _Bindings:
    imports: dict[str, list[Path]] = field(default_factory=dict)
    globs: set[Path] = field(default_factory=set)
    modules: dict[str, Node | None] = field(default_factory=dict)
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


def _module_scope(scope: Node, qualifier: str) -> Node | None:
    """Resolve relative paths from modules, skipping function, trait and impl scopes."""
    current: Node | None = scope
    while current is not None:
        if current.type == "source_file" or (
            current.type == "declaration_list"
            and current.parent is not None
            and current.parent.type == "mod_item"
        ):
            if qualifier == "self" or (qualifier == "crate" and current.type == "source_file"):
                return current
            if qualifier == "super":
                qualifier = "self"
        current = current.parent
    return None


def _conditional(item: Node, data: bytes) -> bool:
    return item.has_error or any(a.guards or a.path == ("cfg",) for a in attributes(item, data))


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
                spelling = node_text(name).removeprefix("r#")
                if item.type == "macro_definition":
                    result.macros.add(spelling)
                elif item.type in {"function_item", "const_item", "static_item"}:
                    result.values.add(spelling)
                else:
                    if item.type == "mod_item":
                        if _conditional(item, data):
                            result.conditional.add(spelling)
                        result.modules[spelling] = (
                            item.child_by_field_name("body")
                            if spelling not in result.types
                            else None
                        )
                    result.types.add(spelling)
            continue
        if item.type == "use_declaration" and (argument := item.child_by_field_name("argument")):
            entries = _use_paths(argument)
            absolute = (argument.text or b"").startswith(b"::")
        elif item.type == "extern_crate_declaration" and name is not None:
            absolute = True
            entries = iter(
                [((node_text(name),), node_text(item.child_by_field_name("alias") or name))]
            )
        else:
            continue
        conditional = _conditional(item, data)
        for path, alias in entries:
            path = tuple(part.removeprefix("r#") for part in path)
            alias = alias.removeprefix("r#")
            if not path or alias == "_":
                continue
            if path[-1] == "self" and len(path) > 1:
                path = path[:-1]
                if alias == "self":
                    alias = path[-1]
            if absolute:
                path = ("", *path)
            if alias == "*":
                result.globs.add(path[:-1] if path[-1] == "*" else path)
            else:
                result.imports.setdefault(alias, []).append(path)
            if conditional:
                result.conditional.add(alias)
    return result


class Names:
    """A missing framework denotes a candidate. A known unrelated binding is skipped."""

    def __init__(
        self,
        source: bytes,
        *,
        frameworks: Mapping[Path, str] = _FRAMEWORKS,
        modules: RustModules | None = None,
    ) -> None:
        self.source = source
        self.modules = modules
        self._frameworks = frameworks
        self._max_path = max(map(len, frameworks), default=0) + 1
        self._bindings: dict[Node, _Bindings] = {}

    def _index(self, scope: Node) -> _Bindings:
        if self.modules and scope in self.modules.bindings:
            return self.modules.bindings[scope]
        if scope not in self._bindings:
            self._bindings[scope] = _bindings(scope, self.source)
        return self._bindings[scope]

    def _module_path(self, scope: Node, path: Path) -> tuple[Node, Path, bool] | None:
        """Consume the part of a path that names visible modules."""
        conditional = False
        while path:
            if path[0] in _RELATIVE:
                target = _module_scope(scope, path[0])
                if self.modules and path[0] == "crate" and target is not None:
                    # The containing file can have a known crate root even if
                    # competing inline modules have no unique directory scope.
                    target = self.modules.root(target)
                elif self.modules and path[0] == "super":
                    origin = _module_scope(scope, "self")
                    if origin is not None and origin in self.modules.bindings:
                        target = self.modules.parents.get(origin)
                if target is None:
                    return None
            else:
                index = self._index(scope)
                target = index.modules.get(path[0])
                if target is None:
                    break
                conditional |= path[0] in index.conditional
            scope, path = target, path[1:]
        return scope, path, conditional

    def _expand(self, scope: Node, path: Path) -> Iterator[tuple[Path, bool]]:
        """Carry uncertainty through alias chains, including relative imports."""
        pending = [(scope, path, False)]
        seen: set[tuple[Node, Path]] = set()
        while pending:
            scope, path, uncertain = pending.pop()
            if path and not path[0]:
                yield path[1:], uncertain
                continue
            target = self._module_path(scope, path)
            if target is None:
                continue
            relative = target[1] != path
            scope, path, conditional = target
            uncertain |= conditional
            # Expanding an alias never shortens the suffix after its first name.
            # Bound growing cycles such as "use a::b as a".
            if not path or len(path) > self._max_path or (scope, path) in seen:
                continue
            seen.add((scope, path))
            prefix = path[0]
            index = self._index(scope)
            if prefix in index.types:
                continue
            options = index.imports.get(prefix)
            if not options:
                # An explicit self/crate/super path must name a local binding.
                if not relative:
                    outer = next(_scopes(scope), None)
                    if outer is not None:
                        pending.append((outer, path, uncertain))
                    else:
                        yield path, uncertain
                continue
            uncertain |= prefix in index.conditional or len(options) > 1
            for imported in options:
                if imported == (prefix,):
                    yield path, uncertain
                else:
                    pending.append((scope, (*imported, *path[1:]), uncertain))

    def _imported(
        self, scope: Node, path: Path, allowed: dict[str, set[str]]
    ) -> tuple[str | None, str] | None:
        names: set[str] = set()
        for expanded, uncertain in self._expand(scope, path):
            match = self._qualified(expanded, allowed)
            if match is not None:
                if not uncertain:
                    return match
                names.add(match[1])
        return (None, names.pop()) if len(names) == 1 else None

    def resolve(
        self,
        node: Node,
        path: Path,
        allowed: dict[str, set[str]],
        *,
        hax_context: bool = False,
        bare: BareName = "candidate",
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
            if first in _RELATIVE:
                return self._imported(scope, path, allowed)
            bindings = self._index(scope)
            if rest and first in bindings.modules:
                return self._imported(scope, path, allowed)
            if bindings.shadows(first, node, qualified=bool(rest)):
                return None
            if first in bindings.imports:
                return self._imported(scope, path, allowed)
            # In a child module, "use super::*" can import a named alias
            # (including an alias for the framework itself).
            inherited = set()
            shadowed = False
            for glob in bindings.globs:
                target = self._module_path(scope, glob)
                if target is None or target[1]:
                    continue
                origin = self._index(target[0])
                if first in origin.imports or origin.shadows(first, node, qualified=bool(rest)):
                    shadowed = True
                    match = self._imported(scope, (*glob, *path), allowed)
                    if match is not None:
                        inherited.add(match)
            if inherited:
                if len(bindings.globs) == 1 and "*" not in bindings.conditional:
                    return inherited.pop()
                names = {match[1] for match in inherited}
                return (None, names.pop()) if len(names) == 1 else None
            if shadowed:
                return None
            if not rest and name in allowed:
                for glob in bindings.globs:
                    options = list(self._expand(scope, glob))
                    if not options:
                        uncertain = True
                    for expanded, conditional in options:
                        framework = self._frameworks.get(expanded)
                        if framework in allowed[name] and _exports(expanded, name):
                            globs.add(framework)
                        uncertain |= conditional or framework is None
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
        if globs or bare == "candidate":
            return None, name
        return ("kani", name) if bare == "kani" else None

    def _qualified(self, path: Path, allowed: dict[str, set[str]]) -> tuple[str, str] | None:
        framework = self._frameworks.get(path[:-1])
        if (
            framework is not None
            and framework in allowed.get(path[-1], ())
            and _exports(path[:-1], path[-1])
        ):
            return framework, path[-1]
        return None
