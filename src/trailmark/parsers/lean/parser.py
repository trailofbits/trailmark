"""Lean 4 declarations and conservative syntax-based graph extraction."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path

from tree_sitter import Node, Parser, Point, Range
from tree_sitter_language_pack import get_language

from trailmark.models.edges import CodeEdge, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import Attribute, CodeUnit, NodeKind
from trailmark.parsers._common import (
    add_contains_edge,
    add_module_node,
    make_location,
    module_id_from_path,
    node_text,
    parse_directory,
)
from trailmark.parsers._evidence import collect_source_evidence
from trailmark.parsers._simple import first_child_type
from trailmark.parsers.lean._resolution import link_symbols
from trailmark.parsers.lean._syntax import (
    DECLARATIONS,
    TYPES,
    Binding,
    Context,
    Declaration,
    Task,
    application,
    docstring,
    field,
    fields,
    parameters,
    qualify,
    type_ref,
)
from trailmark.parsers.lean._terms import TermExtractor


def _where_attribute(error: Node) -> Node | None:
    """The grammar can split an attributed helper out of its where clause."""
    if not error.is_error or not error.children or error.children[0].type != "where":
        return None
    if error.child_count > 1:
        return first_child_type(error, {"attributes"})
    following = error.next_named_sibling
    while following and following.type in {"doc_comment", "block_comment", "line_comment"}:
        following = following.next_named_sibling
    # A damaged tree may expose the attribute alongside the errors in the helper.
    if following is not None and following.type == "attributes":
        return following
    if following is None or not following.has_error:
        return None
    return first_child_type(following, {"attributes"})


def _mask_where_attributes(root: Node, masked: bytearray) -> set[tuple[int, int]]:
    expected: set[tuple[int, int]] = set()
    for error in root.named_children:
        attr = _where_attribute(error)
        if attr is None or attr.has_error or attr.start_point.row != attr.end_point.row:
            continue
        owner = error.prev_named_sibling
        if (
            owner is None
            or owner.type != "declaration"
            or attr.start_point.column <= owner.start_point.column
        ):
            continue
        # An equal-width block comment preserves both indentation and byte positions.
        width = attr.end_byte - attr.start_byte
        if width < 5:
            continue
        masked[attr.start_byte : attr.end_byte] = b"/-" + b" " * (width - 4) + b"-/"
        expected.add((owner.start_byte, error.start_byte))
    return expected


def _where_owners(root: Node) -> set[tuple[int, int]]:
    owners = set()
    for wrapper in root.named_children:
        if wrapper.type != "declaration":
            continue
        definition = first_child_type(wrapper, DECLARATIONS)
        helpers = first_child_type(definition, {"where_decls"}) if definition else None
        if helpers and first_child_type(helpers, {"where_aux_def"}):
            owners.add((wrapper.start_byte, helpers.start_byte))
    return owners


def _parse_root(parser: Parser, source: bytes) -> Node:
    root = parser.parse(source).root_node
    if not root.has_error:
        return root
    masked = bytearray(source)
    expected: set[tuple[int, int]] = set()
    # A file-wide ERROR can hide the next declaration. Allow one more pass
    # when repairing the first batch exposes another attributed helper.
    for _ in range(2):
        found = _mask_where_attributes(root, masked)
        if not found:
            break
        expected.update(found)
        recovered = parser.parse(bytes(masked)).root_node
        if not expected <= _where_owners(recovered):
            break
        root = recovered
        if not root.is_error:
            break
    return root


def _trailing_io_definition(root: Node, source: bytes) -> Node | None:
    """Recover a final definition split between a damaged header and an intact body."""
    if not root.is_error or root.named_child_count < 2:
        return None
    error, body = root.named_children[-2:]
    if not error.is_error or body.type != "do_block" or body.has_error:
        return None
    # Only a grammar token can start recovery. Reparse at most one suffix.
    start = next((n for n in error.children if n.type == "def" and n.start_point.column == 0), None)
    if start is None or start.is_named:
        return None
    # Reject ambiguous scope, quotations and modifiers in damaged syntax.
    prefix = source[: start.start_byte]
    if re.search(rb"\bnamespace\b|`[({\[]", prefix) or re.search(
        rb"\b(?:where|by|private|protected|mutual)\b|@\[", prefix[error.start_byte :]
    ):
        return None
    span = Range(start.start_point, body.end_point, start.start_byte, body.end_byte)
    recovered = Parser(get_language("lean"), included_ranges=[span]).parse(source).root_node
    if recovered.has_error or recovered.named_child_count != 1:
        return None
    wrapper = recovered.named_children[0]
    definition = first_child_type(wrapper, {"def"})
    if wrapper.type != "declaration" or definition is None:
        return None
    result = field(definition, "type")
    if result is None or application(result)[0].text != b"IO":
        return None
    parsed = field(definition, "body")
    return wrapper if parsed and parsed.range == body.range else None


# A damaged file can end with a well-formed command after a named namespace.
# Inspect only delimiters and scope commands, never names in the definition.
_BOUNDARY = re.compile(
    rb'/-|-/|--|\br#+"|\xc2\xab|"|\\["\\]|[(){}\[\]]|'
    rb"\b(?:namespace|end|section|mutual)\b"
)
_CLOSE = {b"(": b")", b"{": b"}", b"[": b"]"}


def _namespace_exit(source: bytes) -> int | None:
    """Find the last matched root exit outside comments, strings and quotations."""
    comment = 0
    quoted = interpolated = False
    skip = 0
    names: list[bytes] = []
    brackets: list[bytes] = []
    exit_at = None
    for token in _BOUNDARY.finditer(source):
        if token.start() < skip:
            continue
        word = token[0]
        if comment:
            comment += (word == b"/-") - (word == b"-/")
        elif word == b'"':
            quoted = not quoted
            interpolated = quoted and source[token.start() - 1 : token.start()] == b"!"
        elif quoted:
            if interpolated and word == b"{":
                if source[token.end() : token.end() + 1] == b"{":
                    skip = token.end() + 1
                else:
                    brackets.append(b"interpolation")
                    quoted = False
        elif word == b"}" and brackets and brackets[-1] == b"interpolation":
            brackets.pop()
            quoted = interpolated = True
        elif word == b"--":
            skip = source.find(b"\n", token.end())
            if skip == -1:
                break
        elif word == b"/-":
            comment = 1
        elif word in _CLOSE:
            brackets.append(_CLOSE[word])
        elif word in _CLOSE.values():
            if not brackets or brackets.pop() != word:
                return None
        elif (
            word not in {b"end", b"namespace"}
            or brackets
            or (token.start() and source[token.start() - 1] != ord("\n"))
        ):
            return None
        else:
            newline = source.find(b"\n", token.end())
            if newline < 0:
                return None
            line = source[token.end() : newline]
            if not re.fullmatch(rb"[ \t]+\w+(?:\.\w+)*[ \t\r]*", line):
                return None
            parts = line.strip().split(b".")
            if word == b"namespace":
                names.extend(parts)
            elif names[-len(parts) :] != parts:
                return None
            else:
                del names[-len(parts) :]
                if not names:
                    exit_at = token.start()
    return None if comment or quoted or brackets or names else exit_at


def _after_namespace(root: Node, source: bytes) -> Node | None:
    """Reparse only a named end command and an explicit public IO definition."""
    if (
        not root.is_error
        or b"public def " not in source
        or not any(n.type == "namespace" and not n.has_error for n in root.named_children)
    ):
        return None
    start = _namespace_exit(source)
    if start is None:
        return None
    span = Range(Point(source.count(b"\n", 0, start), 0), root.end_point, start, root.end_byte)
    suffix = Parser(get_language("lean"), included_ranges=[span]).parse(source).root_node
    commands = [n for n in suffix.named_children if not n.type.endswith("comment")]
    if suffix.has_error or len(commands) != 2 or commands[0].type != "end":
        return None
    wrapper = commands[1]
    if wrapper.type != "declaration" or wrapper.start_point.column != 0:
        return None
    if not first_child_type(wrapper, {"public"}):
        return None
    definition = first_child_type(wrapper, {"def"})
    result = field(definition, "type") if definition else None
    return wrapper if result and application(result)[0].text == b"IO" else None


class LeanParser:
    """Parse Lean 4 without running Lean, Lake, elaboration, or tactics."""

    @property
    def language(self) -> str:
        return "lean"

    def __init__(self) -> None:
        self._parser = Parser(get_language("lean"))

    def parse_file(self, file_path: str) -> CodeGraph:
        graph = self._parse_file(file_path)
        link_symbols(graph)
        return graph

    def _parse_file(self, file_path: str) -> CodeGraph:
        # Directory parsing retains pending lookups until inspected imports merge.
        source = Path(file_path).read_bytes()
        root = _parse_root(self._parser, source)
        graph = CodeGraph(
            language="lean",
            root_path=file_path,
            source_digests={file_path: sha256(source).hexdigest()},
        )
        graph._parse_state.resolved_type_files.add(file_path)
        module = module_id_from_path(file_path)
        add_module_node(root, file_path, module, graph)
        extractor = _Extractor(graph, module, file_path)
        extractor.declarations(root)
        if trailing := _trailing_io_definition(root, source):
            extractor.declaration(trailing)
        elif trailing := _after_namespace(root, source):
            # The damaged prefix may have lost one or more end commands.
            _Extractor(graph, module, file_path).declaration(trailing)
        collect_source_evidence(root, file_path, graph, source=source)
        return graph

    def parse_directory(self, dir_path: str) -> CodeGraph:
        return parse_directory(
            self._parse_file, "lean", dir_path, (".lean",), link_calls=link_symbols
        )


@dataclass(frozen=True)
class _Scope:
    namespace: str
    opens: tuple[str, ...]
    variables: dict[str, Binding]
    mutual_group: str | None


class _Extractor(TermExtractor):
    def __init__(self, graph: CodeGraph, module: str, path: str) -> None:
        super().__init__(graph, module, path)
        self._scopes: list[_Scope] = []

    def scope(self) -> _Scope:
        return _Scope(self.namespace, self.opens, self.variables.copy(), self.mutual_group)

    def restore(self, scope: _Scope) -> None:
        self.namespace, self.opens = scope.namespace, scope.opens
        self.variables, self.mutual_group = scope.variables, scope.mutual_group

    def declarations(self, root: Node) -> None:
        pending: list[Node | _Scope] = list(reversed(root.named_children))
        while pending:
            command = pending.pop()
            if isinstance(command, _Scope):
                self.restore(command)
                continue
            saved = self.scope()
            body = self.command(command)
            if body is not None:
                pending.extend((saved, body))

    def command(self, node: Node) -> Node | None:
        handlers = {
            "import": self.import_,
            "namespace": self.enter,
            "section": self.enter,
            "public_section": self.enter,
            "mutual": self.enter,
            "end": self.leave,
            "open": self.open_,
            "variable": self.variable,
            "set_option": self.option,
            "declaration": self.declaration,
        }
        handler = handlers.get(node.type)
        return handler(node) if handler else None

    def import_(self, node: Node) -> None:
        name = field(node, "name")
        if name is not None:
            target = node_text(name)
            self.graph.dependencies.append(target)
            self.graph.edges.append(
                CodeEdge(
                    self.module, target, EdgeKind.IMPORTS, location=make_location(node, self.path)
                )
            )

    def enter(self, node: Node) -> None:
        self._scopes.append(self.scope())
        if node.type == "mutual":
            self.mutual_group = f"{self.module}@{node.start_byte}"
        if node.type == "namespace":
            name = field(node, "name")
            if name is not None:
                self.namespace = qualify(self.namespace, node_text(name))
                self.namespace_owner(node, self.namespace)

    def leave(self, node: Node) -> None:
        if self._scopes:
            self.restore(self._scopes.pop())

    def open_(self, node: Node) -> Node | None:
        namespaces = fields(node, "namespace")
        only = fields(node, "only")
        restricted = any(node_text(n) in {"hiding", "renaming"} for n in namespaces)
        if not only and not restricted:
            self.opens += tuple(node_text(n).removeprefix("_root_.") for n in namespaces)
        self.variables.update((node_text(n), Binding()) for n in only)
        return field(node, "body")

    def variable(self, node: Node) -> Node | None:
        self.binders(node, Context(self.module, self.variables))
        return field(node, "body")

    def option(self, node: Node) -> Node | None:
        return field(node, "body")

    def declaration(self, wrapper: Node) -> None:
        node = first_child_type(wrapper, DECLARATIONS | TYPES.keys())
        if node is None:
            return
        name = field(node, "name")
        qualified = qualify(
            self.namespace, node_text(name) if name else f"<{node.type}>@{node.start_byte}"
        )
        ident = f"{self.module}:{qualified}"
        parent = self.namespace_owner(wrapper, qualified.rpartition(".")[0])
        declaration = Declaration(parent, self.attributes(wrapper, qualified), docstring(wrapper))
        ctx = Context(ident, self.variables.copy())
        if node.type in TYPES:
            self.type_declaration(node, ctx, declaration)
        else:
            self.run([Task(node, ctx, "function", declaration)])

    def attributes(self, wrapper: Node, qualified: str) -> tuple[Attribute, ...]:
        modifiers = first_child_type(wrapper, {"decl_modifiers"})
        words = node_text(modifiers).split() if modifiers else []
        result = (("lean_qualified_name", qualified), ("lean_private", "private" in words))
        for group in wrapper.named_children:
            if group.type != "attributes":
                continue
            for name in group.children_by_field_name("name"):
                value = name.next_named_sibling
                if (
                    name.text == b"export"
                    and value is not None
                    and value in group.children_by_field_name("arg")
                ):
                    result += (("lean_export", node_text(value)),)
        if "protected" in words:
            result += (("lean_protected", True),)
        if self.mutual_group is not None:
            result += (("_lean_mutual_group", self.mutual_group),)
        return result

    def namespace_owner(self, node: Node, namespace: str) -> str:
        owner, prefix = self.module, ""
        for part in namespace.split(".") if namespace else ():
            prefix = qualify(prefix, part)
            ident = f"{self.module}:{prefix}"
            if ident not in self.graph.nodes:
                self.graph.nodes[ident] = CodeUnit(
                    ident, part, NodeKind.NAMESPACE, make_location(node, self.path)
                )
                add_contains_edge(self.graph, owner, ident)
            owner = ident
        return owner

    def type_declaration(self, node: Node, ctx: Context, declaration: Declaration) -> None:
        kind = NodeKind.TRAIT if node.children[0].type == "class" else TYPES[node.type]
        name = field(node, "name")
        if name is None:
            return
        self.graph.nodes[ctx.owner] = CodeUnit(
            ctx.owner,
            node_text(name),
            kind,
            make_location(node, self.path),
            parameters=parameters(node),
            docstring=declaration.doc,
            attributes=(*declaration.attributes, ("lean_declaration", node.type)),
        )
        add_contains_edge(self.graph, declaration.parent, ctx.owner)
        self.run(
            self.signature(
                node, replace(ctx, reference_context="signature", calls=False, type_uses=True)
            )
        )
        for member in node.named_children:
            if member.type in {"field", "ctor", "ctor_alt"}:
                self.type_member(member, ctx, kind)

    def type_member(self, node: Node, parent: Context, parent_kind: NodeKind) -> None:
        name = field(node, "name")
        if name is None:
            return
        ident = f"{parent.owner}.{node_text(name)}"
        kind = _member_kind(node, parent_kind)
        inherited = tuple(
            (k, v)
            for k, v in self.graph.nodes[parent.owner].attributes
            if k in {"lean_private", "_lean_mutual_group"}
        )
        self.graph.nodes[ident] = CodeUnit(
            ident,
            node_text(name),
            kind,
            make_location(node, self.path),
            parameters=parameters(node),
            return_type=type_ref(node),
            docstring=docstring(node),
            attributes=(
                *inherited,
                ("lean_declaration", node.type),
                ("lean_qualified_name", ident.split(":", 1)[1]),
            ),
        )
        add_contains_edge(self.graph, parent.owner, ident)
        ctx = replace(
            parent.fork(), owner=ident, calls=False, type_uses=True, reference_context="signature"
        )
        tasks = self.signature(node, ctx)
        default = replace(ctx, reference_context="body", type_uses=False)
        tasks += [
            Task(value, default.fork()) for value in fields(node, "value") + fields(node, "default")
        ]
        self.run(tasks)
        parent.bindings[node_text(name)] = Binding(target=ident)


def _member_kind(node: Node, parent: NodeKind) -> NodeKind:
    if node.type != "field":
        return NodeKind.FUNCTION
    return NodeKind.METHOD if parent == NodeKind.TRAIT else NodeKind.STATE_VARIABLE
