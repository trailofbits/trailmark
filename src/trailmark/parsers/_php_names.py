"""PHP namespace and import rules shared by direct calls and callable references."""

from bisect import bisect_right
from dataclasses import dataclass, field
from string import ascii_lowercase, ascii_uppercase

from tree_sitter import Node

from trailmark._paths import lower_suffix
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind

PHP_SUFFIXES = (".php", ".phtml")
_LOWER = str.maketrans(ascii_uppercase, ascii_lowercase)


def php_key(name: str) -> str:
    """Fold ASCII letters for lookup only, keeping declaration IDs unchanged."""
    return name.lstrip("\\").replace("\\", ".").translate(_LOWER)


def literal_method(site: Node) -> bool:
    """A bare name inside braces, as in C::{KEY}(), is still computed."""
    method = site.child_by_field_name("name")
    return (
        method is not None
        and method.type == "name"
        and not any(child.type == "{" for child in site.children)
    )


def _text(node: Node | None) -> str:
    return (node.text or b"").decode("utf-8", errors="replace") if node is not None else ""


@dataclass
class _Namespace:
    start: int
    name: str
    # An import takes effect at its declaration, even in a semicolon namespace.
    classes: dict[str, tuple[int, str]] = field(default_factory=dict)
    functions: dict[str, tuple[int, str]] = field(default_factory=dict)

    def add_statement(
        self, statement: Node, dependencies: dict[str, None], declarations: set[str]
    ) -> None:
        if statement.type in {
            "class_declaration",
            "interface_declaration",
            "trait_declaration",
            "function_definition",
        }:
            name = statement.child_by_field_name("name")
            if name:
                declarations.add(self.qualify(_text(name)))
        if statement.type != "namespace_use_declaration":
            return
        group = statement.child_by_field_name("body")
        prefix = next((c for c in statement.named_children if c.type == "namespace_name"), None)
        stem = _text(prefix) + "\\" if group is not None else ""
        default = statement.child_by_field_name("type")
        for clause in (group or statement).named_children:
            if clause.type != "namespace_use_clause":
                continue
            kind = clause.child_by_field_name("type")
            # In comma lists the first clause carries the type of the entire list.
            if group is None and kind is not None:
                default = kind
            kind = kind or default
            name = next(
                (c for c in clause.named_children if c.type in {"name", "qualified_name"}), None
            )
            if name is None:
                continue
            qualified = (stem + _text(name)).lstrip("\\")
            dependencies[qualified.partition("\\")[0]] = None
            if kind is not None and kind.type == "const":
                continue
            table = self.functions if kind is not None and kind.type == "function" else self.classes
            alias = _text(clause.child_by_field_name("alias")) or qualified.rsplit("\\", 1)[-1]
            table[php_key(alias)] = (statement.end_byte, qualified)

    def qualify(self, name: str) -> str:
        return f"{self.name}\\{name}" if self.name else name


class PhpNames:
    """Index each namespace block separately, including repeated namespace names."""

    def __init__(self, root: Node) -> None:
        scopes = [_Namespace(0, "")]
        dependencies: dict[str, None] = {}
        declarations: set[str] = set()
        for statement in root.named_children:
            if statement.type != "namespace_definition":
                scopes[-1].add_statement(statement, dependencies, declarations)
                continue
            scope = _Namespace(statement.start_byte, _text(statement.child_by_field_name("name")))
            scopes.append(scope)
            body = statement.child_by_field_name("body")
            if body is not None:
                for inner in body.named_children:
                    scope.add_statement(inner, dependencies, declarations)
                scopes.append(_Namespace(statement.end_byte, ""))
        self.dependencies = tuple(dependencies)
        self._scopes = scopes
        self._starts = [scope.start for scope in scopes]
        self.namespace_collisions = declarations.intersection(scope.name for scope in scopes)

    def at(self, node: Node) -> _Namespace:
        return self._scopes[bisect_right(self._starts, node.start_byte) - 1]

    def class_name(self, name: str, node: Node) -> str:
        """Resolve a class name or the namespace prefix of a qualified function."""
        if name.startswith("\\"):
            return name[1:]
        scope = self.at(node)
        head, separator, rest = name.partition("\\")
        if separator and php_key(head) == "namespace":
            return scope.qualify(rest)
        entry = scope.classes.get(php_key(head))
        if entry is not None and entry[0] <= node.start_byte:
            return entry[1] + separator + rest
        return scope.qualify(name)

    def function_name(self, name: str, node: Node) -> tuple[str, bool]:
        """Return the qualified name and whether global fallback is permitted."""
        if "\\" in name:
            return self.class_name(name, node), False
        scope = self.at(node)
        entry = scope.functions.get(php_key(name))
        if entry is not None and entry[0] <= node.start_byte:
            return entry[1], False
        return scope.qualify(name), True


class PhpDeclarations:
    """PHP source declarations shared by call linking and callable discovery."""

    def __init__(self, graph: CodeGraph, owners: dict[str, str]) -> None:
        self.owners = owners
        self.duplicates: set[str] = set()
        self.functions: dict[str, list[str]] = {}
        self.classes: dict[str, list[str]] = {}
        self.methods: dict[tuple[str, str], list[str]] = {}
        self.method_names: set[str] = set()
        for unit in graph.nodes.values():
            if (
                graph.language != "php"
                and lower_suffix(unit.location.file_path) not in PHP_SUFFIXES
            ):
                continue
            if dict(unit.attributes).get("php_duplicate"):
                self.duplicates.add(unit.id)
            owner = graph.nodes.get(owners.get(unit.id, ""))
            if owner is not None and owner.kind not in {NodeKind.MODULE, NodeKind.NAMESPACE}:
                if unit.kind == NodeKind.METHOD:
                    self.method_names.add(php_key(unit.name))
                    self.methods.setdefault((owner.id, php_key(unit.name)), []).append(unit.id)
                continue
            key = php_key(unit.id.rsplit(":", 1)[-1])
            if unit.kind == NodeKind.FUNCTION:
                self.functions.setdefault(key, []).append(unit.id)
            elif unit.kind in {NodeKind.CLASS, NodeKind.INTERFACE, NodeKind.TRAIT, NodeKind.ENUM}:
                self.classes.setdefault(key, []).append(unit.id)

    def unique(self, candidates: list[str]) -> bool:
        return len(candidates) == 1 and candidates[0] not in self.duplicates

    def scoped_methods(self, symbol: str) -> list[str]:
        """A unique method cannot disambiguate two declarations of its class."""
        owner, _, name = php_key(symbol).rpartition(".")
        classes = self.classes.get(owner, [])
        if not self.unique(classes):
            return []
        return self.methods.get((classes[0], name), [])
