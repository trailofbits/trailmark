"""Dafny 4 declarations and explicit references; no verification or lowering."""

from __future__ import annotations

import json
from dataclasses import replace

from tree_sitter import Language, Node

from trailmark.models.annotations import AnnotationKind
from trailmark.models.nodes import Attribute, CodeUnit, NodeKind, NodeOrigin
from trailmark.parsers._common import make_location, node_text
from trailmark.parsers._contracts import add_contract
from trailmark.parsers._formal import FormalParser, Namespace, Scope, Source, walk
from trailmark.parsers._walk import walk_owned
from trailmark.parsers.dafny._linking import link_dafny
from trailmark.parsers.dafny._scopes import SKIP, allocation, ghost_parameters, parameters, scopes
from trailmark.tree_sitter_custom._native import bundled_language

_CONTAINERS = {
    "module_definition": NodeKind.NAMESPACE,
    "class_decl": NodeKind.CLASS,
    "trait_decl": NodeKind.TRAIT,
    "datatype_decl": NodeKind.ENUM,
    "newtype_decl": NodeKind.STRUCT,
}
_FUNCTIONS = {"function_decl", "method_decl", "constructor_decl", "iterator_decl"}
_VALUES = {"synonym_type_decl", "newtype_decl", "field_decl", "constant_field_decl"}
_NAMES = frozenset(
    {"name_segment", "qualified_name", "suffix_expression", "identifier", "this_expression"}
)
_CLAUSES = {
    "requires_clause": AnnotationKind.PRECONDITION,
    "yield_requires_clause": AnnotationKind.PRECONDITION,
    "ensures_clause": AnnotationKind.POSTCONDITION,
    "yield_ensures_clause": AnnotationKind.POSTCONDITION,
    "reads_clause": AnnotationKind.FRAME,
    "modifies_clause": AnnotationKind.FRAME,
    "decreases_clause": AnnotationKind.TERMINATION,
    "invariant_clause": AnnotationKind.INVARIANT,
}
_PROOF = {
    **dict.fromkeys(
        ("assert_statement", "assert_expression", "fn_assert_expression"), AnnotationKind.ASSERTION
    ),
    **dict.fromkeys(
        (
            "assume_statement",
            "assume_expression",
            "fn_assume_expression",
            "expect_statement",
            "expect_expression",
            "fn_expect_expression",
        ),
        AnnotationKind.ASSUMPTION,
    ),
}


def _body_contracts(body: Node, source: Source, owner: str) -> None:
    for node in walk_owned(body, boundaries=SKIP | {"lambda_expression"}):
        if node.type in _CLAUSES:
            loop = node.parent
            if loop is not None and loop.type in {"while_statement", "for_statement"}:
                add_contract(
                    source.graph,
                    owner,
                    node,
                    source.path,
                    _CLAUSES[node.type],
                    keyword=node.type.removesuffix("_clause"),
                    scope="loop",
                    enclosing=loop,
                )
        elif node.type in _PROOF and not node.has_error:
            # A statement-expression also owns the subsequent computation in this grammar.
            # Stop at the semicolon or the proof block, leaving that computation outside.
            parts = node.children
            if any(child.type == "..." for child in parts):
                continue
            end = next((child for child in parts if child.type in {";", "block_statement"}), None)
            if end is not None:
                add_contract(
                    source.graph,
                    owner,
                    parts[0],
                    source.path,
                    _PROOF[node.type],
                    keyword=parts[0].type,
                    scope="body",
                    enclosing=body,
                    data=source.data,
                    last=end,
                )


def _type_contract(node: Node, source: Source, owner: str) -> tuple[Scope, ...]:
    condition = node.child_by_field_name("condition")
    if condition is None or node.has_error:
        return ()
    binder = node.child_by_field_name("binder")
    add_contract(
        source.graph,
        owner,
        condition,
        source.path,
        AnnotationKind.INVARIANT,
        keyword="|",
        scope="type",
        enclosing=node,
    )
    names = frozenset({node_text(binder)}) if binder else frozenset()
    return (Scope(names, condition.start_byte, condition.end_byte, context="contract"),)


def _trigger(node: Node) -> bool:
    return (
        node.type == "attribute"
        and node.parent is not None
        and node.parent.type == "quantifier_var"
        and any(c.type == "identifier" and c.text == b"trigger" for c in node.named_children)
    )


def _spelling(node: Node) -> str | None:
    if node.type == "identifier":
        parent = node.parent
        return (
            node_text(node)
            if parent is not None
            and parent.type in {"constructor_pattern", "id_pattern"}
            and node == parent.named_children[0]
            else None
        )
    if node.type == "this_expression":
        return "this"
    if node.type == "name_segment":
        name = next((n for n in node.named_children if n.type == "identifier"), None)
        return node_text(name) if name is not None else None
    if node.type == "qualified_name":
        return ".".join(node_text(n) for n in node.named_children if n.type == "identifier")
    if node.type == "suffix_expression":
        obj, member = node.child_by_field_name("object"), node.child_by_field_name("member")
        if obj is not None and member is not None:
            head = _head(obj)
            return f"{head}.{node_text(member)}" if head else None
    return None


def _head(node: Node) -> str | None:
    while node.type not in _NAMES and len(node.named_children) == 1:
        node = node.named_children[0]
    return _spelling(node)


def _members(root: Node) -> list[Node]:
    result, pending = [], list(reversed(root.named_children))
    while pending:
        node = pending.pop()
        if node.type in {"module_body", "class_member"}:
            pending.extend(reversed(node.named_children))
        else:
            result.append(node)
    return result


def _imports(nodes: list[Node], env: Namespace) -> Namespace:
    opened, aliases = list(env.opens), env.aliases.copy()
    for node in nodes:
        if node.type == "include_directive":
            text = next((n for n in node.named_children if n.type == "string_literal"), None)
            if text is not None:
                path = node_text(text).strip('"')
                env.source.import_(node, path, relative_path=path, parent=env.parent)
        if node.type != "module_import":
            continue
        target = next((n for n in node.named_children if n.type == "qualified_name"), None)
        if target is None:
            continue
        name = node.child_by_field_name("name")
        canonical = _import_name(node_text(target), env)
        is_open = any(n.type == "opened" for n in node.children)
        env.source.import_(
            node,
            canonical,
            parent=env.parent,
            opened=is_open
            and not node.has_error
            and not any(c.type in {":", "`"} for c in node.children),
        )
        if name:
            aliases[node_text(name)] = canonical
        if is_open:
            opened.append(canonical)
    return replace(env, opens=tuple(opened), aliases=aliases)


def _import_name(name: str, env: Namespace) -> str:
    enclosing = env.name
    while enclosing:
        if f"{enclosing}.{name}" in env.source.modules:
            return f"{enclosing}.{name}"
        enclosing = enclosing.rpartition(".")[0]
    return name


def _role(node: Node, tokens: set[str]) -> str:
    if tokens & {"lemma", "colemma"}:
        return "lemma"
    if "predicate" in tokens or "copredicate" in tokens:
        return "predicate"
    return node.type.removesuffix("_decl")


def _ghost_metadata(node: Node) -> tuple[Attribute, ...]:
    erased = ghost_parameters(node)
    return (("ghost_parameters", json.dumps(erased)),) if erased else ()


def _abstract_module(node: Node) -> bool:
    parent = node.parent
    while parent:
        if parent.type == "module_definition":
            modifier = parent.prev_named_sibling
            while modifier and modifier.type in {"decl_modifier", "line_comment", "block_comment"}:
                if node_text(modifier) == "abstract":
                    return True
                modifier = modifier.prev_named_sibling
        parent = parent.parent
    return False


def _legal_main(node: Node, modifiers: set[str], explicit: bool) -> bool:
    """Reject visible signature restrictions without trying to expand type aliases."""
    kinds = {child.type for child in node.named_children}
    if "generic_parameters" in kinds or (
        not explicit and kinds & {"requires_clause", "modifies_clause"}
    ):
        return False
    groups = [
        [
            formal
            for formal in child.named_children
            if formal.type == "formal" and not any(c.type == "ghost" for c in formal.children)
        ]
        for child in node.named_children
        if child.type == "formals"
    ]
    if not groups or len(groups[0]) > 1 or any(groups[1:]):
        return False
    if groups[0]:
        arg = groups[0][0]
        type_node = next(
            (
                c
                for c in arg.named_children
                if c != arg.child_by_field_name("name") and c.type not in SKIP
            ),
            None,
        )
        if type_node is None:
            return False
        if type_node.type != "named_type" and "".join(node_text(type_node).split()) not in {
            "seq<string>",
            "seq<seq<char>>",
        }:
            return False
    parent = node.parent
    if parent and parent.type == "class_member":
        parent = parent.parent
    return not (
        "static" not in modifiers
        and parent
        and parent.type == "class_decl"
        and any(c.type == "constructor_decl" for c in _members(parent))
    )


def _main_attributes(node: Node, modifiers: set[str]) -> tuple[Attribute, ...]:
    # The compiler checks for the attribute's presence, even for {:main false}.
    explicit = any(
        n.type == "attribute" and n.named_children and node_text(n.named_children[0]) == "main"
        for n in node.named_children
    )
    name = node.child_by_field_name("name")
    if not explicit and (not name or node_text(name) != "Main"):
        return ()
    if _abstract_module(node):
        return (("dafny_main", False),)
    attrs: tuple[Attribute, ...] = (("dafny_main", True),) if explicit else ()
    if not _legal_main(node, modifiers, explicit):
        attrs += (("dafny_invalid_main", True),)
    return attrs


class DafnyParser(FormalParser):
    """Extract source declarations with lexical binding and explicit ghost roles."""

    language = "dafny"
    extensions = (".dfy",)
    link = staticmethod(link_dafny)

    def load_language(self) -> Language:
        return Language(bundled_language("dafny"))

    def extract(self, root: Node, source: Source) -> None:
        self._constructors = frozenset(
            node_text(name)
            for node in walk(root, SKIP)
            if node.type == "datatype_ctor"
            and (name := node.child_by_field_name("name")) is not None
        )
        pending = [(root, "")]
        while pending:
            node, namespace = pending.pop()
            if node.type == "module_definition" and (name := node.child_by_field_name("name")):
                namespace = f"{namespace}.{node_text(name)}" if namespace else node_text(name)
                source.module_name(namespace)
            pending.extend((child, namespace) for child in node.named_children)
        self._declarations(root, Namespace(source))

    def _declarations(self, root: Node, env: Namespace) -> None:
        nodes = _members(root)
        env = _imports(nodes, env)
        modifiers: set[str] = set()
        for node in nodes:
            if node.type == "decl_modifier":
                modifiers.add(node_text(node))
                continue
            self._declaration(node, env, modifiers)
            modifiers = set()

    def _declaration(self, node: Node, env: Namespace, modifiers: set[str]) -> None:
        if node.type in _CONTAINERS:
            self._container(node, env, modifiers)
        elif node.type in _FUNCTIONS:
            self._function(node, env, modifiers)
        elif node.type == "datatype_ctor":
            self._constructor(node, env)
        elif node.type in _VALUES:
            self._value(node, env, modifiers)

    def _container(self, node: Node, env: Namespace, modifiers: set[str]) -> None:
        name = node.child_by_field_name("name")
        if name is None:
            return
        owner = env.source.declare(
            node,
            node_text(name),
            node.type.removesuffix("_decl"),
            namespace=env.name,
            parent=env.parent,
            kind=_CONTAINERS[node.type],
            attributes=(("ghost", "ghost" in modifiers),),
        )
        child = env.child(node_text(name), owner)
        env.source.module_name(child.name)
        if node.type == "newtype_decl" and (condition := node.child_by_field_name("condition")):
            bindings = _type_contract(node, env.source, owner)
            self._references(condition, owner, env, bindings=bindings, context="contract")
        for clause in node.named_children:
            if clause.type == "refines_clause" and not clause.has_error:
                self._references(clause, owner, env, context="refinement")
            if clause.type == "extends_clause" and not clause.has_error:
                # Only the outer trait is a base. Type arguments are not parents.
                for base in clause.named_children:
                    if base.type == "named_type":
                        for part in base.named_children:
                            if part.type == "qualified_name":
                                self._references(part, owner, env, context="extends")
        self._declarations(node, child)

    def _constructor(self, node: Node, env: Namespace) -> None:
        name = node.child_by_field_name("name")
        if name is None:
            return
        outer = env.name.rpartition(".")[0]
        alias = f"{outer}.{node_text(name)}" if outer else node_text(name)
        owner = env.source.declare(
            node,
            node_text(name),
            "constructor",
            namespace=env.name,
            parent=env.parent,
            parameters=parameters(node),
            attributes=(
                (
                    "executable",
                    not dict(
                        env.source.graph.nodes[env.parent or env.source.module].attributes
                    ).get("ghost", False),
                ),
                ("qualified_aliases", json.dumps([alias])),
            )
            + _ghost_metadata(node),
        )
        for formal in (n for n in node.named_children if n.type == "datatype_formal"):
            field = formal.child_by_field_name("name")
            if field:
                env.source.declare(
                    formal,
                    node_text(field),
                    "field",
                    namespace=f"{env.name}.{node_text(name)}",
                    parent=owner,
                    kind=NodeKind.STATE_VARIABLE,
                    attributes=(
                        ("ghost", any(c.type == "ghost" for c in formal.children)),
                        ("qualified_aliases", json.dumps([f"{env.name}.{node_text(field)}"])),
                    ),
                )

    def _value(self, node: Node, env: Namespace, modifiers: set[str]) -> None:
        kind = NodeKind.STRUCT if "type" in node.type else NodeKind.STATE_VARIABLE
        for name in node.children_by_field_name("name"):
            owner = env.source.declare(
                node,
                node_text(name),
                "type" if kind == NodeKind.STRUCT else "field",
                namespace=env.name,
                parent=env.parent,
                kind=kind,
                attributes=(("ghost", "ghost" in modifiers), ("executable", False)),
            )
            bindings = _type_contract(node, env.source, owner) if kind == NodeKind.STRUCT else ()
            if node.type == "constant_field_decl" and not node.has_error:
                parts = iter(node.children)
                if any(part.type == ":=" for part in parts):
                    initializer = next((p for p in parts if p.is_named and not p.is_extra), None)
                    if initializer is not None:
                        _body_contracts(initializer, env.source, owner)
            self._references(node, owner, env, bindings=bindings, context="initializer")

    def _function(self, node: Node, env: Namespace, modifiers: set[str]) -> None:
        name = node.child_by_field_name("name")
        tokens = {n.type for n in node.children if not n.is_named}
        role = _role(node, tokens)
        ghost = "ghost" in modifiers or bool(
            tokens
            & {"lemma", "colemma", "least", "greatest", "twostate", "inductive", "copredicate"}
        )
        assumed = any(
            n.type == "attribute" and any(node_text(c) == "axiom" for c in n.named_children)
            for n in node.named_children
        )
        attrs: tuple[Attribute, ...] = (("executable", not ghost), ("assumed", assumed))
        if role == "method":
            attrs += _main_attributes(node, modifiers)
        attrs += _ghost_metadata(node)
        parent = env.source.graph.nodes[env.parent or env.source.module]
        owner = env.source.declare(
            node,
            node_text(name) if name else f"<{role}>",
            role,
            namespace=env.name,
            parent=env.parent,
            kind=NodeKind.METHOD
            if parent.kind in {NodeKind.CLASS, NodeKind.TRAIT}
            else NodeKind.FUNCTION,
            parameters=parameters(node),
            attributes=attrs,
        )
        bindings = scopes(node, self._constructors)
        callbacks = _callback_bindings(node, owner, env.source, bindings)
        for region in node.named_children:
            if region == name or region.type in SKIP:
                continue
            if region.type in _CLAUSES:
                kind = _CLAUSES[region.type]
                keyword = (
                    None
                    if kind in {AnnotationKind.PRECONDITION, AnnotationKind.POSTCONDITION}
                    else region.type.removesuffix("_clause")
                )
                add_contract(
                    env.source.graph, owner, region, env.source.path, kind, keyword=keyword
                )
            context = "contract" if region.type.endswith("_clause") else "type"
            if region.type in {"function_body", "block_statement"}:
                _body_contracts(region, env.source, owner)
                context = "proof" if ghost else "body"
                if region.type == "function_body" and "by" in tokens and "method" in tokens:
                    context = "contract"
            self._references(
                region, owner, env, bindings=bindings, context=context, callbacks=callbacks
            )

    @staticmethod
    def _references(
        node: Node,
        owner: str,
        env: Namespace,
        *,
        bindings: tuple[Scope, ...] = (),
        context: str,
        callbacks: dict[int, str] | None = None,
    ) -> None:
        heads = set()
        members = {}
        for part in walk(node, SKIP):
            if (head := part.child_by_field_name("function")) is not None:
                heads.add(head.start_byte)
            elif constructed := allocation(part):
                head, member = constructed
                heads.add(head.start_byte)
                members[head.start_byte] = member
        env.source.references(
            owner,
            node,
            _NAMES,
            namespace=env.name,
            opens=env.opens,
            aliases={"this": env.name, **env.aliases},
            scopes=bindings,
            skip=SKIP,
            application_heads=frozenset(heads),
            member_applications=members,
            bound_applications=callbacks,
            context=context,
            spelling=_spelling,
            proof_annotation=_trigger,
        )


def _callback_bindings(
    root: Node, owner: str, source: Source, bindings: tuple[Scope, ...]
) -> dict[int, str]:
    """Retain arrow-typed parameter applications without choosing an implementation."""
    formals = next((n for n in root.named_children if n.type == "formals"), None)
    if formals is None:
        return {}
    callbacks = {
        node_text(name): (formal, name)
        for formal in formals.named_children
        if formal.type == "formal" and not any(c.type == "ghost" for c in formal.children)
        if any(c.type == "arrow_type" for c in formal.named_children)
        if (name := formal.child_by_field_name("name")) is not None
    }
    result = {}
    for node in walk(root, SKIP):
        head = node.child_by_field_name("function")
        name = _spelling(head) if head is not None and head.type in _NAMES else None
        if head is None or name is None or name not in callbacks:
            continue
        formal, declared = callbacks[name]
        parameter_scope = Scope(frozenset({name}), formal.end_byte, root.end_byte)
        if any(
            scope != parameter_scope and scope.blocks(name, head.start_byte) for scope in bindings
        ):
            continue
        ident = f"proxy.unresolved:{owner}.$parameter.{name}"
        source.graph.nodes.setdefault(
            ident,
            CodeUnit(
                ident,
                name,
                NodeKind.PROXY,
                make_location(declared, source.path),
                origin=NodeOrigin.PROXY,
                attributes=(("executable", True), ("bound_callable", "parameter")),
            ),
        )
        result[head.start_byte] = ident
    return result
