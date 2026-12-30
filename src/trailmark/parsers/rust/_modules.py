"""Directory-local Rust module ownership for ordinary calls and contract imports."""

from __future__ import annotations

from collections import Counter, defaultdict
from pathlib import Path

from tree_sitter import Node, Parser, Tree

from trailmark.models._replace import replace
from trailmark.models.edges import CodeEdge, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind, SourceLocation
from trailmark.parsers._bindings import call_scope_index, local_binding_edge
from trailmark.parsers._common import (
    link_cross_file_calls,
    make_location,
    module_id_from_path,
    node_text,
    planned_source,
    walk_source_files,
)
from trailmark.parsers.rust._contract_names import _Bindings, _bindings, _scopes
from trailmark.parsers.rust._contract_syntax import attributes

type _Providers = dict[Node, list[tuple[Node, str]]]


def _overridden(item: Node) -> bool:
    """An explicit file attribute makes conventional file lookup unsafe."""
    previous = item.prev_named_sibling
    while previous is not None and (previous.is_extra or previous.type == "attribute_item"):
        if previous.type == "attribute_item":
            attribute = next((c for c in previous.named_children if c.type == "attribute"), None)
            if (
                attribute is None
                or not attribute.named_children
                or node_text(attribute.named_children[0]) in {"path", "cfg_attr"}
            ):
                return True
        previous = previous.prev_named_sibling
    return False


def _block_import(
    node: Node,
    path: tuple[str, ...],
    indexes: dict[Node, _Bindings],
    source: bytes,
    *,
    blocked: bool,
) -> tuple[tuple[str, ...], Node] | None:
    """Expand from the call outwards. Each alias sees only its declaring block and parents.

    None leaves lexical items to the file resolver. An empty path blocks fallback.
    """
    origin = None
    for block in _scopes(node):
        if block.type != "block":
            continue
        if block not in indexes:
            indexes[block] = _bindings(block, source)
        index = indexes[block]
        seen: set[str] = set()
        while path:
            head = path[0].removeprefix("r#")
            if head in {"crate", "self", "super", ""}:
                return (path, origin) if origin is not None else None
            if head in (index.types if len(path) > 1 else index.values):
                return None
            options = index.imports.get(head)
            if not options:
                # Only the file resolver can establish membership of a nearer glob.
                if index.globs:
                    return None
                break
            if len(options) != 1 or head in index.conditional or head in seen:
                return (), block
            if origin is None and blocked:
                # A block item can shadow an outer parameter or let binding.
                # A visible let in this block or a nearer value still wins.
                value = call_scope_index(node, "rust").declaration(node, head, ordered=True)
                if value is None or value.start_byte >= block.start_byte:
                    return None
            seen.add(head)
            origin = block
            path = options[0] + path[1:]
    return (path, origin) if origin is not None else None


class RustModules:
    """Index only selected syntax. Keep trees and lookup state out of the merged graph."""

    def __init__(self, directory: str, parser: Parser) -> None:
        self.files: dict[Path, tuple[bytes, Tree]] = {}
        self.bindings: dict[Node, _Bindings] = {}
        self.parents: dict[Node, Node] = {}
        self.ids: dict[Node, str] = {}
        self.scopes: dict[str, Node] = {}
        self.visibility: dict[tuple[Node, str], str] = {}
        self.functions: dict[tuple[Node, str], str | None] = {}
        self.local_paths: dict[tuple[str, SourceLocation], tuple[str, ...]] = {}
        self.has_kani = False
        for path in walk_source_files(directory, (".rs",)):
            selected = planned_source(path)
            if selected is None or selected[1] != "rust":
                continue
            source = Path(path).read_bytes()
            self.has_kani |= b"kani" in source
            self.files[Path(path)] = source, parser.parse(source)
        providers: _Providers = defaultdict(list)
        for file, (source, tree) in self.files.items():
            self._index_file(file, source, tree.root_node, providers)
        self._connect(providers)

    def _index_file(self, file: Path, source: bytes, root: Node, providers: _Providers) -> None:
        folder = (
            file.parent if file.name in {"lib.rs", "main.rs", "mod.rs"} else file.with_suffix("")
        )
        pending: list[tuple[Node, Path | None, str]] = [
            (root, folder, module_id_from_path(str(file)))
        ]
        while pending:
            scope, directory_path, owner = pending.pop()
            index = self.bindings[scope] = _bindings(scope, source)
            self.ids[scope] = owner
            self.scopes[owner] = scope
            modules = [
                (item, node_text(name))
                for item in scope.named_children
                if item.type == "mod_item" and (name := item.child_by_field_name("name"))
            ]
            counts = Counter(name.removeprefix("r#") for _, name in modules)
            for item, spelling in modules:
                name = spelling.removeprefix("r#")
                if counts[name] != 1:
                    continue
                blocked = name in index.conditional or _overridden(item)
                if body := item.child_by_field_name("body"):
                    # An inline module has a lexical parent even when its
                    # existence is conditional. Do not discover files through it.
                    self.parents[body] = scope
                    child_dir = directory_path / name if directory_path and not blocked else None
                    pending.append((body, child_dir, f"{owner}.{spelling}"))
                    continue
                if blocked or directory_path is None:
                    continue
                paths = (directory_path / f"{name}.rs", directory_path / name / "mod.rs")
                matches = [self.files[p][1].root_node for p in paths if p in self.files]
                if len(matches) == 1 and matches[0] != scope:
                    providers[matches[0]].append((scope, name))
            self._index_functions(scope, owner, source)

    def _index_functions(self, scope: Node, owner: str, source: bytes) -> None:
        for item in scope.named_children:
            if item.type != "function_item" or not (ident := item.child_by_field_name("name")):
                continue
            key = (scope, node_text(ident).removeprefix("r#"))
            self.visibility[key] = next(
                (node_text(c) for c in item.named_children if c.type == "visibility_modifier"),
                "",
            )
            self.functions[key] = (
                None
                if key in self.functions
                or item.has_error
                or any(a.path == ("cfg",) for a in attributes(item, source))
                else f"{owner}:{node_text(ident)}"
            )

    def _connect(self, providers: _Providers) -> None:
        """A file with competing parents or cyclic ownership has no unique crate."""
        for child, owners in providers.items():
            if len(owners) == 1:
                self.parents[child] = owners[0][0]
        self.roots: dict[Node, Node] = {}
        for scope in self.bindings:
            chain: dict[Node, int] = {}
            current = scope
            while current in self.parents and current not in self.roots:
                if current in chain:
                    for member in list(chain)[chain[current] :]:
                        if member.type == "source_file":
                            del self.parents[member]
                    break
                chain[current] = len(chain)
                current = self.parents[current]
            for member in reversed(chain):
                parent = self.parents.get(member, member)
                self.roots[member] = self.roots.get(parent, parent)
        for child, owners in providers.items():
            if child in self.parents:
                parent, name = owners[0]
                self.bindings[parent].modules[name] = child

    def root(self, scope: Node) -> Node:
        return self.roots.get(scope, scope)

    def record_imports(
        self, graph: CodeGraph, uses: list[tuple[str, Node]], source: bytes
    ) -> dict[SourceLocation, SourceLocation]:
        """Keep the declaring scope for each expanded path without moving the call."""
        origins: dict[SourceLocation, SourceLocation] = {}
        blocks: set[Node] = set()
        unindexed: dict[str, set[str]] = defaultdict(set)
        for owner, parent in {(owner, item.parent) for owner, item in uses}:
            if parent is None:
                continue
            if parent.type == "block":
                blocks.add(parent)
            elif owner not in self.scopes and ":" not in owner:
                # A competing module has no unique directory scope. Its
                # explicit imports still prevent lookup by bare name.
                unindexed[owner].update(_bindings(parent, source).imports)
        if not blocks and not unindexed:
            return origins
        indexes = {block: _bindings(block, source) for block in blocks}
        aliases = {name for index in indexes.values() for name in index.imports}
        root = self.files[Path(graph.root_path)][1].root_node
        for i, edge in enumerate(graph.edges):
            if edge.kind != EdgeKind.CALLS or not edge.location:
                continue
            module = edge.source_id.partition(":")[0]
            attributes = dict(edge.attributes)
            blocked = attributes.get("binding_reason") == "lexical_callable"
            if attributes.get("binding_blocked") and not blocked:
                continue
            prefix = f"{edge.source_id}.$binding." if blocked else f"{module}:"
            path = tuple(edge.target_id.removeprefix(prefix).split("::"))
            name = path[0].removeprefix("r#")
            key = (edge.source_id, edge.location)
            if name in unindexed.get(module, ()):
                self.local_paths[key] = ()
                continue
            if name not in aliases:
                continue
            point = (edge.location.start_line - 1, edge.location.start_col or 0)
            node = root.named_descendant_for_point_range(point, point)
            if node is None:
                continue
            expanded = _block_import(node, path, indexes, source, blocked=blocked)
            if expanded is None:
                continue
            target, origin = expanded
            self.local_paths[key] = target
            if not target:
                continue
            # Resolve local methods and modules from the importing block.
            # A nested alias at the call cannot change this path.
            origins[edge.location] = make_location(origin, graph.root_path)
            spelling = "::".join(target)
            graph.edges[i] = (
                local_binding_edge(edge, spelling) if blocked else replace(edge, target_id=spelling)
            )
        return origins

    def _target(self, scope: Node, path: tuple[str, ...]) -> str | None:
        caller = scope
        seen: set[tuple[Node, str]] = set()
        while path:
            head, path = path[0].removeprefix("r#"), path[1:]
            if head == "crate":
                scope = self.root(scope)
            elif head == "super":
                if scope not in self.parents:
                    return None
                scope = self.parents[scope]
            elif head != "self":
                index = self.bindings[scope]
                if head in index.conditional:
                    return None
                if head in index.imports:
                    options = index.imports[head]
                    if (
                        len(options) != 1
                        or (scope, head) in seen
                        or head in index.values
                        or head in index.types
                    ):
                        return None
                    seen.add((scope, head))
                    path = options[0] + path
                elif not path:
                    key = (scope, head)
                    access = self.visibility.get(key)
                    if access not in {"pub", "pub(crate)"}:
                        # Children may use a private item of an ancestor. A
                        # pub(super) item is visible throughout the parent.
                        boundary = (
                            self.parents.get(scope, scope) if access == "pub(super)" else scope
                        )
                        while caller != boundary:
                            if caller not in self.parents:
                                return None
                            caller = self.parents[caller]
                    return self.functions.get(key)
                elif (child := index.modules.get(head)) and child in self.bindings:
                    scope = child
                else:
                    return None
        return None

    def _link(self, edge: CodeEdge, graph: CodeGraph) -> CodeEdge:
        if edge.kind != EdgeKind.CALLS or dict(edge.attributes).get("binding_blocked"):
            return edge
        module = edge.source_id.partition(":")[0]
        scope = self.scopes.get(module)
        path = self.local_paths.get((edge.source_id, edge.location)) if edge.location else None
        if path != () and edge.target_id in graph.nodes:
            return edge
        if path is None:
            if scope is None:
                return edge
            raw = edge.target_id.removeprefix(f"{module}:")
            if "." in raw:
                return edge
            path = tuple(raw.split("::"))
            name = path[0].removeprefix("r#")
            if name not in self.bindings[scope].imports and (
                len(path) == 1
                or (
                    name not in {"self", "super", "crate"}
                    and name not in self.bindings[scope].modules
                )
            ):
                return edge
        target = self._target(scope, path) if scope else None
        if target and target in graph.nodes and graph.nodes[target].kind == NodeKind.FUNCTION:
            return replace(edge, target_id=target)
        # An explicit unresolved import cannot fall through to an unrelated unique name.
        return replace(
            edge,
            target_id=f"use({edge.target_id})" if edge.target_id in graph.nodes else edge.target_id,
            attributes=(*edge.attributes, ("import_binding", True)),
        )

    def link_calls(self, graph: CodeGraph) -> None:
        graph.edges[:] = [self._link(edge, graph) for edge in graph.edges]
        for child, parent in self.parents.items():
            if (
                child.type == "source_file"
                and self.ids[parent] in graph.nodes
                and self.ids[child] in graph.nodes
            ):
                graph.edges.append(CodeEdge(self.ids[parent], self.ids[child], EdgeKind.CONTAINS))
        link_cross_file_calls(graph)
