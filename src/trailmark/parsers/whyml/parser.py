"""A bounded WhyML syntax frontend; no Why3 transformations or clone expansion."""

import json
import re
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from tree_sitter import Language, Node

from trailmark.models.annotations import AnnotationKind, ContractScope
from trailmark.models.nodes import Attribute, NodeKind, TypeRef
from trailmark.parsers._common import node_text
from trailmark.parsers._contracts import add_contract
from trailmark.parsers._formal import FormalParser, Namespace, Scope, Source, parse_regions, walk
from trailmark.parsers.whyml._scopes import SKIP, parameters, scopes
from trailmark.tree_sitter_custom._native import bundled_language

_NAMES = frozenset(
    {"identifier", "qualified_identifier", "constructor_identifier", "operator", "operator_name"}
)
_KINDS = {"type_declaration": NodeKind.STRUCT, "field_declaration": NodeKind.STATE_VARIABLE}
_CLAUSES = {
    "requires": AnnotationKind.PRECONDITION,
    "ensures": AnnotationKind.POSTCONDITION,
    "invariant": AnnotationKind.INVARIANT,
    "variant": AnnotationKind.TERMINATION,
    "diverges": AnnotationKind.TERMINATION,
    "reads": AnnotationKind.FRAME,
    "writes": AnnotationKind.FRAME,
    "alias": AnnotationKind.FRAME,
    "assert": AnnotationKind.ASSERTION,
    "check": AnnotationKind.ASSERTION,
    "assume": AnnotationKind.ASSUMPTION,
}
_PATTERN_ATOMS = frozenset({"identifier", "unit", "number", "boolean", "parenthesized_expression"})
_PATTERN_NODES = _PATTERN_ATOMS | {
    "application",
    "constructor_identifier",
    "qualified_identifier",
    "comment",
}


def _name(node: Node) -> str:
    """Use the parenthesized declaration spelling for infix and prefix uses."""
    if node.type == "operator_name":
        node = next((child for child in node.named_children if child.type == "operator"), node)
    return f"({node_text(node)})" if node.type == "operator" else node_text(node)


def _metadata(node: Node, path: str, group: int | None) -> tuple[str, tuple[Attribute, ...]]:
    tokens = {c.type for c in node.children if not c.is_named}
    role = next(
        (t for t in ("axiom", "lemma", "goal", "predicate", "function", "constant") if t in tokens),
        node.type.removesuffix("_declaration"),
    )
    executable = node.type in {
        "let_declaration",
        "val_declaration",
        "constructor_declaration",
        "recursive_binding",
    } and not tokens & {
        "ghost",
        "lemma",
    }
    erased = [
        node_text(n)
        for p in node.children_by_field_name("parameter")
        if any(c.type == "ghost" for c in p.children)
        for n in p.children_by_field_name("name")
    ]
    attrs: tuple[Attribute, ...] = (
        ("executable", executable),
        ("ghost", "ghost" in tokens),
        ("assumed", role == "axiom"),
    )
    if group is not None:
        attrs += (("recursive_group", f"{path}:{group}"),)
    if erased:
        attrs += (("ghost_parameters", json.dumps(erased)),)
    return role, attrs


def _runtime_scopes(node: Node, env: Namespace) -> tuple[Scope, ...]:
    bindings = scopes(node)
    spelling = WhyMLParser._spelling(node, env)
    for expression in walk(node, SKIP):
        if expression.type != "binary_expression" or len(expression.named_children) < 2:
            continue
        left, right = expression.named_children[0], expression.named_children[-1]
        tokens_ = {c.type for c in expression.children}
        if tokens_ & {"by", "so"} or (
            "<-" in tokens_ and spelling(left) in env.source.ghost_fields
        ):
            bindings += (Scope(frozenset(), right.start_byte, right.end_byte, context="proof"),)
    return bindings


def _constructor(node: Node) -> bool:
    return node.type == "constructor_identifier" or (
        node.type == "qualified_identifier" and node_text(node).rsplit(".", 1)[-1][0].isupper()
    )


def _is_postcondition(body: Node, keyword: str) -> bool:
    parts = [child for child in body.children if not child.is_extra]
    if body.type != "binary_expression" or len(parts) != 3 or parts[1].type != "->":
        return False
    pattern, _, expression = parts
    if node_text(expression) == "_":
        return False
    if any(part.type not in _PATTERN_NODES for part in walk(pattern)):
        return False
    if keyword == "returns" and pattern.type in _PATTERN_ATOMS:
        return True
    return _constructor(pattern.child_by_field_name("function") or pattern)


def _clause(
    node: Node,
    source: Source,
    owner: str,
    scope: ContractScope | None = None,
    enclosing: Node | None = None,
) -> None:
    if node.has_error:
        return
    keyword = node.children[0].type
    bodies = node.children_by_field_name("body")
    if not bodies and keyword not in {"reads", "writes", "alias", "diverges"}:
        return
    if any(
        node_text(body) == "_" or any(p.type == "unsupported_keyword" for p in walk(body))
        for body in bodies
    ):
        return
    kind = _CLAUSES.get(keyword)
    if keyword in {"returns", "raises"}:
        tokens = {c.type for c in node.children}
        if keyword == "raises" and "|" not in tokens and all(map(_constructor, bodies)):
            kind = AnnotationKind.EXCEPTIONAL_CONDITION
        elif "," not in tokens and all(_is_postcondition(body, keyword) for body in bodies):
            kind = AnnotationKind.POSTCONDITION
    if kind:
        add_contract(
            source.graph,
            owner,
            node,
            source.path,
            kind,
            scope=scope,
            enclosing=enclosing,
            keyword=None if keyword in {"requires", "ensures"} else keyword,
        )


def _body_contracts(body: Node, source: Source, owner: str) -> None:
    pending = [body]
    while pending:
        part = pending.pop()
        if part.type in SKIP or part.type == "lambda_expression":
            continue
        if part.type == "let_expression" and part.child_by_field_name("parameter"):
            if (continuation := part.child_by_field_name("body")) is not None:
                pending.append(continuation)
        elif part.type == "assert_expression":
            _clause(part, source, owner, "body", body)
        elif part.type == "contract":
            loop = part.parent
            if (
                loop is not None
                and loop.type in {"while_expression", "for_expression"}
                and part.children[0].type in {"invariant", "variant"}
            ):
                _clause(part, source, owner, "loop", loop)
        else:
            pending.extend(reversed(part.named_children))


def _add_contracts(node: Node, source: Source, owner: str) -> None:
    if node.type not in {
        "val_declaration",
        "let_declaration",
        "recursive_binding",
        "type_declaration",
    }:
        return
    # A malformed sibling clause need not obscure a clean, independently delimited one.
    if node.has_error and any(
        child.has_error and child.type not in {"contract", "recursive_binding"}
        for child in node.children
    ):
        return
    for child in node.named_children:
        if child.type != "contract":
            continue
        if child.children[0].type == "invariant":
            if node.type == "type_declaration":
                _clause(child, source, owner, "type", node)
        elif node.type != "type_declaration":
            _clause(child, source, owner)
    if (body := node.child_by_field_name("body")) is not None:
        _body_contracts(body, source, owner)


class WhyMLParser(FormalParser):
    """Extract explicit program and specification dependencies in WhyML."""

    language = "whyml"
    extensions = (".mlw", ".why")

    def load_language(self) -> Language:
        return Language(bundled_language("whyml"))

    def extract(self, root: Node, source: Source) -> None:
        source.ordered_declarations()
        for node in walk(root):
            if node.type == "unsupported_keyword":
                source.unsupported(node, f"WhyML {node_text(node)} syntax is not modeled")
        implicit = Namespace(source, Path(source.path).stem.capitalize())
        for node in self._items(root, source.data):
            if node.type == "module_declaration":
                self._container(node, Namespace(source))
            elif node.type in {"use_declaration", "clone_declaration"}:
                implicit = self._import(node, implicit)
            elif node.type.endswith("_declaration") or node.type == "proposition":
                source.module_name(implicit.name)
                self._declaration(node, implicit)

    def _items(self, root: Node, data: bytes) -> list[Node]:
        if not root.has_error:
            return list(root.named_children)
        comments = [(n.start_byte, n.end_byte) for n in walk(root) if n.type == "comment"]
        starts = [
            m.start()
            for m in re.finditer(rb"(?m)^(?:module|theory)\s+[A-Z]", data)
            if not any(start <= m.start() < end for start, end in comments)
        ]
        if not starts:
            return list(root.named_children)
        regions = list(zip(starts, [*starts[1:], len(data)], strict=True))
        return [
            n for n in parse_regions(self._parser, data, regions) if n.type == "module_declaration"
        ]

    def _container(self, root: Node, env: Namespace) -> str:
        name = root.child_by_field_name("name")
        if name is None:
            return env.name
        owner = env.source.declare(
            root,
            node_text(name),
            "module" if not env.name else "scope",
            namespace=env.name,
            parent=env.parent,
            kind=NodeKind.NAMESPACE,
        )
        env = env.child(node_text(name), owner)
        env.source.module_name(env.name)
        env.source.module_name(f"{Path(env.source.path).stem}.{env.name}")
        for node in root.named_children:
            if node.type == "scope_declaration":
                nested = self._container(node, env)
                if any(c.type in {"import", "export"} for c in node.children):
                    env = replace(env, opens=(*env.opens, nested))
            elif node.type in {"use_declaration", "clone_declaration"}:
                env = self._import(node, env)
            elif node.type.endswith("_declaration") or node.type == "proposition":
                self._declaration(node, env)
        return env.name

    @staticmethod
    def _import(node: Node, env: Namespace) -> Namespace:
        imported = node.child_by_field_name("module")
        if imported is None:
            return env
        imported_name = node_text(imported)
        env.source.import_(node, imported_name, parent=env.parent)
        if node.type == "clone_declaration":
            env.source.unsupported(
                node, "WhyML clone substitutions and generated declarations are not expanded"
            )
            return env
        alias = node.child_by_field_name("alias")
        canonical = imported_name.rsplit(".", 1)[-1]
        if any(c.type == "export" for c in node.children):
            env.source.reexports(env.name, (canonical,))
        aliases = {
            **env.aliases,
            imported_name: canonical,
            node_text(alias) if alias else canonical: canonical,
        }
        opened = alias is None or any(c.type in {"import", "export"} for c in node.children)
        return replace(env, aliases=aliases, opens=(*env.opens, canonical) if opened else env.opens)

    def _declaration(self, node: Node, env: Namespace, *, group: int | None = None) -> None:
        source, namespace, parent = env.source, env.name, env.parent
        name = node.child_by_field_name("name")
        if name is None:
            self._meta(node, env)
            return
        if node.type == "let_declaration" and any(c.type == "rec" for c in node.children):
            group = node.start_byte
        role, attrs = _metadata(node, source.path, group)
        owner = source.declare(
            node,
            _name(name),
            role,
            namespace=namespace,
            parent=parent,
            kind=_KINDS.get(node.type, NodeKind.FUNCTION),
            parameters=parameters(node),
            attributes=attrs,
        )
        _add_contracts(node, source, owner)
        self._references(node, owner, env, executable=dict(attrs).get("executable") is True)
        typed = node.child_by_field_name("type")
        if typed is not None:
            unit = source.graph.nodes[owner]
            result = node_text(typed)
            if typed.type == "named_results" and not typed.has_error:
                types = [
                    node_text(t)
                    for part in typed.named_children
                    if (t := part.child_by_field_name("type")) is not None
                ]
                result = types[0] if len(types) == 1 else f"({', '.join(types)})"
            source.graph.nodes[owner] = replace(unit, return_type=TypeRef(result))
        for child in node.named_children:
            if child.type == "recursive_binding":
                self._declaration(child, env, group=group)
        for child in walk(node):
            if child != node and child.type in {"field_declaration", "constructor_declaration"}:
                self._declaration(child, replace(env, parent=owner))

    @staticmethod
    def _meta(node: Node, env: Namespace) -> None:
        if node.type == "meta_declaration":
            env.source.references(
                env.parent or env.source.module,
                node,
                _NAMES,
                namespace=env.name,
                opens=env.opens,
                aliases=env.aliases,
                context="specification",
                spelling=_name,
            )

    def _references(self, node: Node, owner: str, env: Namespace, *, executable: bool) -> None:
        name = node.child_by_field_name("name")
        bindings = _runtime_scopes(node, env)
        heads = frozenset(
            head.start_byte
            for n in walk(node, SKIP)
            if n.type in {"application", "binary_expression"}
            if (head := n.child_by_field_name("function")) is not None and head.type in _NAMES
        )
        for child in node.named_children:
            if child == name or child.type in {"record_type", "variant_type", "recursive_binding"}:
                continue
            context = (
                "body"
                if child == node.child_by_field_name("body") and executable
                else "type"
                if child == node.child_by_field_name("type") or child.type == "binder"
                else "specification"
            )
            env.source.references(
                owner,
                child,
                _NAMES,
                namespace=env.name,
                opens=env.opens,
                aliases=env.aliases,
                scopes=bindings,
                skip=SKIP,
                context=context,
                application_heads=heads,
                spelling=self._spelling(node, env),
            )

    @staticmethod
    def _spelling(root: Node, env: Namespace) -> Callable[[Node], str]:
        types = {p.name: p.type_ref.name for p in parameters(root) if p.type_ref is not None}

        def spelling(node: Node) -> str:
            if node.type == "operator" and (
                node.parent is None or node.parent.has_error or node_text(node) in {".", "..", "|"}
            ):
                return "_"
            if (
                node.parent
                and node.parent.type == "record_assignment"
                and node == node.parent.child_by_field_name("name")
            ):
                return "_"
            value = _name(node)
            base, dot, member = value.partition(".")
            if dot and base in types:
                return f"{env.name}.{types[base]}.{member}"
            return value

        return spelling
