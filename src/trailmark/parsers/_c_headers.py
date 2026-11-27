"""Root-bounded header reads shared by one C directory parse."""

from collections import deque
from collections.abc import Iterator, Mapping
from hashlib import sha256
from pathlib import Path

from tree_sitter import Node, Parser, Tree

from trailmark.models._parsing import CHeaderFacts

_MAX_HEADER_BYTES = 4 * 1024 * 1024

_DIRECTIVES = frozenset({"preproc_def", "preproc_function_def", "preproc_call", "preproc_include"})


def _directive_nodes(root: Node) -> Iterator[Node]:
    source = root.text or b""
    offset = root.start_byte
    pending = [root]
    while pending:
        node = pending.pop()
        if node.type in _DIRECTIVES:
            yield node
        else:
            pending.extend(
                child
                for child in reversed(node.named_children)
                if source.find(b"#", child.start_byte - offset, child.end_byte - offset) >= 0
            )


def _include_spelling(node: Node) -> str | None:
    if node.type != "preproc_include":
        return None
    include = node.child_by_field_name("path")
    if include is None or include.type != "string_literal" or include.text is None:
        return None
    return include.text.decode()[1:-1]


def header_facts(grammar: str, source: bytes, root: Node) -> CHeaderFacts:
    """Record what header lookups read from a tree, so they need not parse it again."""
    return CHeaderFacts(
        grammar,
        sha256(source).digest(),
        tuple(_include_spelling(node) for node in _directive_nodes(root)),
        frozenset(_external_prototypes(root)),
    )


class HeaderSources:
    """Cache headers only for the current operation, including failed lookups.

    ``prepared`` maps canonical paths to facts recorded while parsing those
    files with ``parser``'s grammar. A fact replaces a parse only when the file
    passes the same checks as a read and its bytes still have the same digest.
    """

    def __init__(
        self,
        root: Path,
        parser: Parser,
        prepared: Mapping[Path, CHeaderFacts] | None = None,
    ) -> None:
        self.root = root.resolve()
        self.parser = parser
        self._prepared = prepared or {}
        self._verified: dict[Path, CHeaderFacts | None] = {}
        self._headers: dict[Path, Tree | None] = {}
        self._directives: dict[int, tuple[Node, ...]] = {}
        self._conditions: dict[int, dict[int, bool]] = {}
        self._included: dict[str, set[str]] = {}
        self._links: dict[Path, list[Path]] = {}
        self._current_directives: tuple[Node, tuple[Node, ...]] | None = None
        self._resolved: dict[Path, Path | None] = {}
        self._prototypes: dict[Path, set[str]] = {}

    def resolve(self, path: Path) -> Path | None:
        """Memoize canonical paths only for this analysis operation."""
        if path not in self._resolved:
            try:
                self._resolved[path] = path.resolve()
            except (OSError, RuntimeError):
                self._resolved[path] = None
        return self._resolved[path]

    def included_files(self, source: str) -> set[str]:
        """Resolve bounded, literal quoted include paths for linkage visibility."""
        if source in self._included:
            return self._included[source]
        found: set[str] = set()
        pending = deque([(Path(source), 0)])
        while pending and len(found) < 128:
            path, depth = pending.popleft()
            if depth >= 16:
                continue
            for target in self._direct_includes(path):
                if len(found) >= 128:
                    break
                if str(target) not in found:
                    found.add(str(target))
                    pending.append((target, depth + 1))
        self._included[source] = found
        return found

    def _direct_includes(self, path: Path) -> list[Path]:
        resolved = self.resolve(path)
        if resolved is None:
            return []
        path = resolved
        if path not in self._links:
            facts = self._facts(path)
            if facts is not None:
                self._links[path] = [
                    target
                    for spelling in facts.includes
                    if (target := self._quoted_target(spelling, path)) is not None
                ]
            else:
                root = self.get(path)
                self._links[path] = self._include_paths(root, path) if root is not None else []
        return self._links[path]

    def _facts(self, path: Path) -> CHeaderFacts | None:
        """Prepared facts for a canonical path that ``get`` would read and parse."""
        if path in self._headers or not path.is_relative_to(self.root):
            return None
        if path not in self._verified:
            facts = self._prepared.get(path)
            if facts is not None and self._digest(path) != facts.digest:
                facts = None
            self._verified[path] = facts
        return self._verified[path]

    @staticmethod
    def _digest(path: Path) -> bytes | None:
        try:
            if not path.is_file() or path.stat().st_size > _MAX_HEADER_BYTES:
                return None
            return sha256(path.read_bytes()).digest()
        except OSError:
            return None

    def _include_paths(self, root: Node, path: Path) -> list[Path]:
        return [
            target
            for node in self.directives(root, path)
            if (target := self._quoted_include(node, path)) is not None
        ]

    def _quoted_include(self, node: Node, path: Path) -> Path | None:
        return self._quoted_target(_include_spelling(node), path)

    def _quoted_target(self, spelling: str | None, path: Path) -> Path | None:
        if spelling is None:
            return None
        for base in (path.parent, self.root):
            target = self.resolve(base / spelling)
            if target is not None and target.is_relative_to(self.root) and self._available(target):
                return target
        return None

    def _available(self, path: Path) -> bool:
        resolved = self.resolve(path)
        if resolved is not None and self._facts(resolved) is not None:
            return True
        return self.get(path) is not None

    def include(self, node: Node, path: Path) -> tuple[Path, Node] | None:
        """Find a quoted include beside its source, then at the analysis root."""
        target = self._quoted_include(node, path)
        root = self.get(target) if target is not None else None
        return (target, root) if target is not None and root is not None else None

    def conditions(self, root: Node, path: Path) -> dict[int, bool]:
        """Cache ancestry only while its header tree is retained by this operation."""
        if path.suffix.lower() != ".h":
            return {}
        return self._conditions.setdefault(root.id, {})

    def get(self, path: Path) -> Node | None:
        resolved = self.resolve(path)
        if resolved is None or not resolved.is_relative_to(self.root):
            return None
        if resolved not in self._headers:
            self._headers[resolved] = self._read(resolved)
        tree = self._headers[resolved]
        return tree.root_node if tree is not None else None

    def parse_file(self, path: Path) -> tuple[bytes, Tree]:
        resolved = path.resolve()
        cached = self._headers.get(resolved)
        if cached is not None:
            return cached.root_node.text or b"", cached
        source = path.read_bytes()
        tree = self.parser.parse(source)
        self._prototypes[resolved] = _external_prototypes(tree.root_node)
        self._links[resolved] = self._include_paths(tree.root_node, resolved)
        if path.suffix.lower() == ".h":
            self._headers[resolved] = tree
        return source, tree

    def external_declarations(self, path: str) -> set[str]:
        resolved = self.resolve(Path(path))
        if resolved is None:
            return set()
        if resolved not in self._prototypes:
            facts = self._facts(resolved)
            if facts is not None:
                self._prototypes[resolved] = set(facts.prototypes)
            else:
                root = self.get(resolved)
                self._prototypes[resolved] = (
                    _external_prototypes(root) if root is not None else set()
                )
        return self._prototypes[resolved]

    def _read(self, path: Path) -> Tree | None:
        try:
            if not path.is_file() or path.stat().st_size > _MAX_HEADER_BYTES:
                return None
            source = path.read_bytes()
        except OSError:
            return None
        return self.parser.parse(source)

    def directives(self, root: Node, path: Path) -> tuple[Node, ...]:
        if self._current_directives is not None and self._current_directives[0] == root:
            return self._current_directives[1]
        if root.id not in self._directives:
            nodes = tuple(_directive_nodes(root))
            if path.suffix.lower() != ".h":
                self._current_directives = root, nodes
                return nodes
            self._directives[root.id] = nodes
        return self._directives[root.id]


def function_prototype_name(declarator: Node, *, cpp_block: bool = False) -> str | None:
    """Distinguish a function prototype from a function-pointer variable."""
    current = declarator
    while current.type in {"pointer_declarator", "reference_declarator"}:
        nested = current.child_by_field_name("declarator")
        if nested is None:
            return None
        current = nested
    if current.type != "function_declarator":
        return None
    if cpp_block and _cpp_object_initializer(current, declarator.parent):
        return None
    name = current.child_by_field_name("declarator")
    return (
        name.text.decode() if name is not None and name.type == "identifier" and name.text else None
    )


def _cpp_object_initializer(function: Node, declaration: Node | None) -> bool:
    if declaration is not None and any(
        child.type == "storage_class_specifier" and child.text == b"extern"
        for child in declaration.named_children
    ):
        return False
    parameters = function.child_by_field_name("parameters")
    if parameters is None:
        return False
    return any(
        parameter.type == "parameter_declaration"
        and parameter.child_by_field_name("declarator") is None
        and (kind := parameter.child_by_field_name("type")) is not None
        and kind.type
        not in {
            "primitive_type",
            "sized_type_specifier",
            "struct_specifier",
            "enum_specifier",
            "union_specifier",
        }
        and not any(child.type == "type_qualifier" for child in parameter.named_children)
        for parameter in parameters.named_children
    )


def _external_prototypes(root: Node) -> set[str]:
    names = set()
    pending = [root]
    while pending:
        node = pending.pop()
        if node.type == "declaration":
            if not any(
                c.type == "storage_class_specifier" and c.text == b"static"
                for c in node.named_children
            ):
                names.update(
                    name
                    for d in node.children_by_field_name("declarator")
                    if (name := function_prototype_name(d))
                )
        elif node.type not in {
            "function_definition",
            "struct_specifier",
            "class_specifier",
            "enum_specifier",
        }:
            pending.extend(node.named_children)
    return names
