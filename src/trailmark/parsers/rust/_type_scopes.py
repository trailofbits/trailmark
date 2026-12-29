"""Resolve Rust function signature types in their syntactic scopes."""

from __future__ import annotations

from collections import Counter
from dataclasses import replace

from tree_sitter import Node

from trailmark.models.nodes import TYPE_KINDS, CodeUnit
from trailmark.parsers._common import node_text
from trailmark.parsers.rust._contract_names import _bindings, _conditional
from trailmark.parsers.rust._scopes import _lexical_scopes, _member_target, _Resolution


class SignatureTypes:
    """Block items are visible throughout their own block, regardless of item order."""

    def __init__(self, context: _Resolution, source: bytes) -> None:
        self.source = source
        self.context = context
        self.imports = {
            (node.parent, alias): target
            for imports in context.imports.values()
            for alias, target, node in imports
        }
        self.types = {
            node: unit
            for key, node in context.declarations.items()
            if (unit := context.graph.nodes.get(key)) is not None and unit.kind in TYPE_KINDS
        }
        self.names = Counter(unit.name.removeprefix("r#") for unit in self.types.values())
        self.local_types = {
            (unit.id.rpartition(".")[0], unit.name.removeprefix("r#"))
            for unit in self.types.values()
            if "." in unit.id.partition(":")[2]
        }
        self.scopes: dict[Node, dict[str, CodeUnit | None]] = {}
        self.scoped_names: dict[str, set[str]] = {}

    def _index(self, scope: Node) -> dict[str, CodeUnit | None]:
        if params := scope.child_by_field_name("type_parameters"):
            return {
                node_text(key).removeprefix("r#"): None
                for param in params.named_children
                if param.type == "type_parameter" and (key := param.child_by_field_name("name"))
            }
        # Associated types in an impl or trait require qualification.
        if scope.type not in {"source_file", "block"} and not (
            scope.type == "declaration_list" and scope.parent and scope.parent.type == "mod_item"
        ):
            return {}

        index = _bindings(scope, self.source)
        items: dict[str, CodeUnit | None] = dict.fromkeys(index.types)
        # A nearer import can hide a local type. Leave ordinary cross-file lookup
        # alone when the imported name has no competing declaration here.
        for name, paths in index.imports.items():
            if name in self.names or any(path[-1] != name for path in paths):
                items[name] = None
            if name in index.types or len(paths) > 1 or name in index.conditional:
                self.imports.pop((scope, name), None)
        if index.globs:
            items["*"] = None
            if len(index.globs) > 1 or "*" in index.conditional:
                self.imports.pop((scope, "*"), None)
        for item in scope.named_children:
            if (target := self.types.get(item)) is None:
                continue
            name = target.name.removeprefix("r#")
            if name not in index.imports and not _conditional(item, self.source):
                items[name] = target
        return items

    def _only_import(self, scope: Node, name: str, alias: str) -> bool:
        """The bare-name pass can keep a sole type if this import actually names it."""
        target = self.imports.get((scope, alias))
        if target is None or self.names[name] != 1:
            return False
        if alias == "*":
            target = _member_target(target, name, self.context, None)
        unit = self.context.graph.nodes.get(target) if target else None
        return unit is not None and unit.kind in TYPE_KINDS and unit.name == name

    def resolve(self, unit: CodeUnit, decl: Node, spelling: str) -> CodeUnit | None:
        name = spelling.removeprefix("r#")
        scope: Node | None = decl
        target = None
        while scope is not None and scope.type != "mod_item":
            if scope not in self.scopes:
                self.scopes[scope] = self._index(scope)
            items = self.scopes[scope]
            if name in items or ("*" in items and name in self.names):
                target = items.get(name)
                alias = name if name in items else "*"
                if target is None and self._only_import(scope, name, alias):
                    return None
                break
            scope = scope.parent
        else:
            if name not in self.names:
                return None
        # Keep ordinary name resolution from adding another target, even for a
        # type that appears only in an inaccessible sibling block.
        if (
            target is None
            or spelling != target.name
            or any((owner, name) in self.local_types for owner in _lexical_scopes(unit.id))
        ):
            self.scoped_names.setdefault(unit.id, set()).add(spelling)
        return target

    def preserve_bare_names(self) -> None:
        """Save only ambiguous bare spellings that generic lookup could revisit."""
        graph = self.context.graph
        for key, names in self.scoped_names.items():
            unit = graph.nodes[key]
            bare = {p.type_ref.name for p in unit.parameters if p.type_ref}
            if unit.return_type:
                bare.add(unit.return_type.name)
            names.intersection_update(bare)
            names.difference_update(p.name for p in unit.type_parameters)
            if names:
                attr = ("rust_scoped_type_names", " ".join(sorted(names)))
                graph.nodes[key] = replace(unit, attributes=(*unit.attributes, attr))
