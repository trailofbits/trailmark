"""Framework-specific Rust contract syntax. No macro expansion or cfg evaluation."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING

from tree_sitter import Node

from trailmark.models.annotations import AnnotationKind as Kind
from trailmark.models.annotations import ContractScope
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import SourceLocation
from trailmark.parsers._contracts import add_contract, span
from trailmark.parsers._walk import walk_owned
from trailmark.parsers.rust._contract_names import BareName, Names
from trailmark.parsers.rust._contract_syntax import (
    Attribute,
    attributes,
    cfg_guards,
    path_parts,
    shadowed_callee,
    spec_fields,
)
from trailmark.parsers.rust._verus import (
    body_contracts,
    declaration_clauses,
    invariant_target,
    record_clause,
    type_invariant,
    verus_item,
)

if TYPE_CHECKING:
    from trailmark.parsers.rust._modules import RustModules

_FUNCTIONS = {"function_item", "function_signature_item", "closure_expression"}
_TYPES = {"struct_item", "enum_item"}
_LOOPS = {"for_expression", "while_expression", "loop_expression"}
_BOUNDARIES = frozenset(
    _FUNCTIONS
    | _TYPES
    | {
        "macro_invocation",
        "macro_definition",
        "trait_item",
        "mod_item",
        "impl_item",
        "attribute_item",
        "const_item",
        "static_item",
    }
)
_CONTAINERS = (
    _TYPES
    | _FUNCTIONS
    | _LOOPS
    | {
        "trait_item",
        "impl_item",
        "mod_item",
        "foreign_mod_item",
        "source_file",
        "block",
        "if_expression",
        "match_expression",
        "match_arm",
        "let_declaration",
        "unsafe_block",
        "async_block",
    }
)
_CONTRACTS = {"kani", "hax", "prusti", "creusot"}
_BOUNDARY = {"hacspec_unsafe", "in_hacspec", "unsafe_hacspec", "not_hacspec"}
_ATTRIBUTES = {
    "requires": _CONTRACTS,
    "ensures": _CONTRACTS,
    "modifies": {"kani"},
    "panics_if": {"kani"},
    "panics_only_if": {"kani"},
    "loop_invariant": {"kani"},
    "loop_modifies": {"kani"},
    "loop_decreases": {"kani"},
    "ensures_ref": {"hax"},
    "decreases": {"hax"},
    "refine": {"hax"},
    "refinement_type": {"hax"},
    "invariant": {"prusti", "creusot"},
    "terminates": {"prusti"},
    "after_expiry": {"prusti"},
    "assert_on_expiry": {"prusti"},
    "trusted": {"prusti", "creusot"},
    "maintains": {"creusot"},
    "variant": {"creusot"},
    "spec": {"anodized"},
    **dict.fromkeys(_BOUNDARY, {"hacspec_rust"}),
}
_MARKERS = {"attributes": {"hax"}, "proof": {"kani"}, "proof_for_contract": {"kani"}}
_FUNCTION_CLAUSES = {
    "requires": Kind.PRECONDITION,
    "ensures": Kind.POSTCONDITION,
    "ensures_ref": Kind.POSTCONDITION,
    "modifies": Kind.FRAME,
    "panics_if": Kind.EXCEPTIONAL_CONDITION,
    "panics_only_if": Kind.EXCEPTIONAL_CONDITION,
    "decreases": Kind.TERMINATION,
    "terminates": Kind.TERMINATION,
    "variant": Kind.TERMINATION,
    "after_expiry": Kind.PLEDGE,
    "assert_on_expiry": Kind.PLEDGE,
    "trusted": Kind.VERIFICATION_BOUNDARY,
    "maintains": Kind.INVARIANT,
    **dict.fromkeys(_BOUNDARY, Kind.VERIFICATION_BOUNDARY),
}
_TYPE_CLAUSES = {
    "refinement_type": Kind.INVARIANT,
    "invariant": Kind.INVARIANT,
}
_LOOP_CLAUSES = {
    "loop_invariant": Kind.INVARIANT,
    "loop_modifies": Kind.FRAME,
    "loop_decreases": Kind.TERMINATION,
    "invariant": Kind.INVARIANT,
    "variant": Kind.TERMINATION,
}
_ANODIZED = {
    "requires": Kind.PRECONDITION,
    "ensures": Kind.POSTCONDITION,
    "maintains": Kind.INVARIANT,
    "decreases": Kind.TERMINATION,
}
_MACROS = {
    "assert_eq": set(),
    "assert_ne": set(),
    "loop_invariant": {"hax"},
    "loop_decreases": {"hax"},
    "assert": {"hax"},
    "assert_prop": {"hax"},
    "assume": {"hax"},
    "body_invariant": {"prusti"},
    "body_variant": {"prusti"},
    "prusti_assert": {"prusti"},
    "prusti_assert_eq": {"prusti"},
    "prusti_assert_ne": {"prusti"},
    "prusti_assume": {"prusti"},
    "proof_assert": {"creusot"},
    "assert_bytes_eq": {"hacspec_rust"},
    "assert_secret_array_eq": {"hacspec_rust"},
    "assert_secret_seq_eq": {"hacspec_rust"},
}
_CALLS = {"assume": {"kani"}, "assert": {"kani"}, "check": {"kani"}}
_ASSERT_MACROS = {"assert", "assert_eq", "assert_ne"}
_LOOP_MACROS = {
    "loop_invariant": Kind.INVARIANT,
    "loop_decreases": Kind.TERMINATION,
    "body_invariant": Kind.INVARIANT,
    "body_variant": Kind.TERMINATION,
}


@dataclass(frozen=True)
class Clause:
    framework: str | None
    keyword: str
    kind: Kind
    first: Node
    last: Node
    scope: ContractScope | None
    enclosing: Node | SourceLocation | None
    guards: tuple[str, ...]


def _context(node: Node) -> Iterator[Node]:
    parent = node.parent
    while parent is not None:
        if parent.type in _CONTAINERS:
            yield parent
        parent = parent.parent


def _loop(node: Node) -> Node | None:
    parent = node.parent
    while parent is not None and parent.type not in _FUNCTIONS:
        if parent.type in _LOOPS:
            return parent
        parent = parent.parent
    return None


def _has_operand(tree: Node | None) -> bool:
    # Rust's token trees and argument lists can consist entirely of commas and comments.
    return tree is not None and any(not item.is_extra for item in tree.named_children)


class RustContracts:
    """Associate attributes and proof expressions with declared Rust owners."""

    def __init__(
        self, source: bytes, path: str, graph: CodeGraph, modules: RustModules | None = None
    ) -> None:
        self.source = source
        self.path = path
        self.graph = graph
        self.names = Names(source, modules=modules)
        # Kani supplies the only supported function calls. All other body
        # forms require an attribute or a macro invocation, even with aliases.
        self._has_kani = modules.has_kani if modules else b"kani" in source
        self._check_bodies = self._has_kani or b"#" in source or b"!" in source
        self._attrs: dict[Node, list[Attribute]] = {}
        self._containers: dict[Node, tuple[bool, tuple[str, ...]]] = {}
        self._types: Counter[str] = Counter()
        self._invariants: list[tuple[str, Clause]] = []

    def _attributes(self, node: Node) -> list[Attribute]:
        if node not in self._attrs:
            self._attrs[node] = attributes(node, self.source)
        return self._attrs[node]

    def _container(self, node: Node) -> tuple[bool, tuple[str, ...]]:
        if node not in self._containers:
            items = self._attributes(node)
            hax = any(
                not attr.guards
                and self.names.resolve(node, attr.path, _MARKERS) == ("hax", "attributes")
                for attr in items
            )
            self._containers[node] = hax, cfg_guards(items, self.source)
        return self._containers[node]

    def _context(self, node: Node) -> tuple[bool, tuple[str, ...]]:
        hax = False
        guards: list[str] = []
        for parent in reversed(list(_context(node))):
            enabled, predicates = self._container(parent)
            hax |= enabled
            guards.extend(predicates)
        guards.extend(cfg_guards(self._attributes(node), self.source))
        return hax, tuple(guards)

    def inherit_verus_context(self, root: Node, invocation: Node) -> None:
        """Connect the independently parsed Verus tree to its Rust invocation."""
        self._containers[root] = self._context(invocation)

    def guards(self, node: Node) -> tuple[str, ...]:
        return self._context(node)[1]

    def declaration(
        self, node: Node, scope: ContractScope | None = None, *, end: Node | None = None
    ) -> Iterator[Clause]:
        items = self._attributes(node)
        if not items or any(
            c.has_error for c in node.children if c != node.child_by_field_name("body")
        ):
            return
        hax, guards = self._context(node)
        rules = _FUNCTION_CLAUSES
        if scope == "loop":
            rules = _LOOP_CLAUSES
        elif scope == "type":
            rules = _TYPE_CLAUSES
        elif scope == "field":
            rules = {"refine": Kind.INVARIANT}
        enclosing = span(items[0].first, end or node, self.path) if scope else None
        for item in items:
            resolved = self.names.resolve(node, item.path, _ATTRIBUTES, hax_context=hax)
            if resolved is None:
                continue
            framework, name = resolved
            args = item.arguments
            if name not in _BOUNDARY | {"trusted", "terminates"} and not _has_operand(args):
                continue
            if name == "spec" and args is not None:
                for keyword, start, last, inner_guards in spec_fields(args, self.source):
                    if keyword not in _ANODIZED or scope == "field":
                        continue
                    if scope == "type" and keyword != "maintains":
                        continue
                    if scope == "loop" and keyword not in {"maintains", "decreases"}:
                        continue
                    yield Clause(
                        framework,
                        keyword,
                        _ANODIZED[keyword],
                        start,
                        last,
                        scope,
                        enclosing or span(item.first, item.last, self.path),
                        (*guards, *item.guards, *inner_guards),
                    )
            elif name in rules:
                if (
                    name == "invariant"
                    and framework is not None
                    and (
                        (scope == "loop" and framework != "creusot")
                        or (scope == "type" and framework != "prusti")
                    )
                ):
                    continue
                yield Clause(
                    framework,
                    name,
                    rules[name],
                    item.first,
                    item.last,
                    scope,
                    enclosing,
                    (*guards, *item.guards),
                )

    def attach(self, owner: str, clauses: Iterator[Clause] | list[Clause]) -> None:
        for clause in clauses:
            add_contract(
                self.graph,
                owner,
                clause.first,
                self.path,
                clause.kind,
                framework=clause.framework,
                candidate=clause.framework is None,
                keyword=clause.keyword,
                scope=clause.scope,
                enclosing=clause.enclosing,
                guards=clause.guards,
                last=clause.last,
                data=self.source,
            )

    def observe(self, node: Node, owner: str | None) -> None:
        if owner is None:
            return
        if node.type in _TYPES:
            self._types[owner] += 1
            if not verus_item(node):
                self.attach(owner, self.declaration(node, "type"))
                self._fields(node, owner)
        elif node.type in {"function_item", "closure_expression"}:
            if node.type == "function_item":
                self._type_invariant(node, owner)
            if verus_item(node):
                name = node.child_by_field_name("name")
                if node.type == "function_item" and (name is None or name.type != "identifier"):
                    return
                for clause in declaration_clauses(node, self.source):
                    record_clause(self.graph, owner, clause, self.path, guards=self.guards(node))
                if not type_invariant(node, self.source):
                    body_contracts(
                        self.graph,
                        owner,
                        node.child_by_field_name("body"),
                        self.path,
                        self.source,
                        self.guards,
                    )
            else:
                if node.type == "function_item":
                    self.attach(owner, self.declaration(node))
                if self._check_bodies:
                    self._body(node, owner)

    def finish(self) -> None:
        """An impl or a free invariant predicate can precede its type declaration."""
        for target, clause in self._invariants:
            if self._types[target] == 1:
                self.attach(target, [clause])

    def _fields(self, node: Node, owner: str) -> None:
        body = node.child_by_field_name("body")
        if body is None:
            return
        for part in walk_owned(body, boundaries=frozenset({"field_declaration", "attribute_item"})):
            if part.type == "field_declaration":
                self.attach(owner, self.declaration(part, "field"))
            elif part.type == "ordered_field_declaration_list":
                for typed in part.children_by_field_name("type"):
                    previous = typed.prev_named_sibling
                    start = (
                        previous if previous and previous.type == "visibility_modifier" else typed
                    )
                    self.attach(owner, self.declaration(start, "field", end=typed))

    def _creusot_invariant(self, node: Node) -> Node | None:
        name = node.child_by_field_name("name")
        if name is None or name.text != b"invariant":
            return None
        impl = next(_context(node), None)
        if (
            impl is None
            or impl.type != "impl_item"
            or not (trait := impl.child_by_field_name("trait"))
        ):
            return None
        resolved = self.names.resolve(impl, path_parts(trait), {"Invariant": {"creusot"}})
        return impl if resolved == ("creusot", "Invariant") else None

    def _type_invariant(self, node: Node, owner: str) -> None:
        if node.has_error:
            return
        if type_invariant(node, self.source):
            target = invariant_target(node, owner)
            framework, keyword, enclosing = "verus", "verifier::type_invariant", node.parent
        elif (impl := self._creusot_invariant(node)) is not None:
            target = owner.rpartition(".")[0]
            framework, keyword, enclosing = "creusot", "Invariant::invariant", impl
        else:
            return
        body = node.child_by_field_name("body")
        if not target or body is None or body.text != self.source[body.start_byte : body.end_byte]:
            return
        parts = [c for c in body.named_children if not c.is_extra]
        if not parts:
            return
        _, guards = self._context(node)
        clause = Clause(
            framework, keyword, Kind.INVARIANT, parts[0], parts[-1], "type", enclosing, guards
        )
        self._invariants.append((target, clause))

    def _body(self, node: Node, owner: str) -> None:
        body = node.child_by_field_name("body")
        if body is None:
            return
        function = node
        if node.type == "closure_expression":
            function = next((n for n in _context(node) if n.type == "function_item"), node)
        harness = next(
            (
                attr
                for attr in self._attributes(function)
                if (match := self.names.resolve(node, attr.path, _MARKERS)) and match[0] == "kani"
            ),
            None,
        )
        for part in walk_owned(body, boundaries=_BOUNDARIES, root_is_owner=False):
            if part.type in _LOOPS:
                self.attach(owner, self.declaration(part, "loop"))
            elif not part.has_error and (
                part.type == "macro_invocation"
                or (part.type == "call_expression" and self._has_kani)
            ):
                self.attach(owner, self._invocation(part, body, harness))

    def _invocation(self, node: Node, body: Node, harness: Attribute | None) -> Iterator[Clause]:
        macro = node.type == "macro_invocation"
        head = node.child_by_field_name("macro" if macro else "function")
        if head is None or head.type not in {"identifier", "scoped_identifier"}:
            return
        path = path_parts(head)
        # Unqualified calls like check(x) need some evidence of a framework.
        # Only fall back to the harness for an otherwise unbound assertion.
        bare: BareName = "candidate"
        if not macro or path == ("assume",):
            bare = "skip"
        elif len(path) == 1 and path[0] in _ASSERT_MACROS:
            bare = "kani" if harness is not None else "skip"
        resolved = self.names.resolve(node, path, _MACROS if macro else _CALLS, bare=bare)
        if resolved is None:
            return
        framework, name = resolved
        extra_guards = harness.guards if macro and framework == "kani" and harness else ()
        if not macro and len(path) == 1 and shadowed_callee(node, path[0]):
            return
        tree = next((c for c in node.named_children if c.type in {"arguments", "token_tree"}), None)
        if not _has_operand(tree):
            return
        _, guards = self._context(node)
        if name in _LOOP_MACROS:
            if (loop := _loop(node)) is not None:
                yield Clause(framework, name, _LOOP_MACROS[name], node, node, "loop", loop, guards)
            return
        kind = Kind.ASSUMPTION if name in {"assume", "prusti_assume"} else Kind.ASSERTION
        if name == "proof_assert":
            for attr in self._attributes(node):
                if self.names.resolve(node, attr.path, _ATTRIBUTES) == ("creusot", "trusted"):
                    kind = Kind.ASSUMPTION
                    extra_guards = attr.guards
                    break
        yield Clause(framework, name, kind, node, node, "body", body, (*guards, *extra_guards))
