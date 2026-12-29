"""Bounded declaration and forwarding macros from literal source definitions."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from tree_sitter import Node, Parser

from trailmark.parsers._binding_index import lexical_declaration
from trailmark.parsers._c_headers import function_prototype_name
from trailmark.parsers._common import node_text
from trailmark.parsers._walk import walk_owned
from trailmark.parsers.c._headers import HeaderSources
from trailmark.parsers.c._recovery import _TOKENS, _directive_text

_IDENTIFIER = re.compile(r"[A-Za-z_]\w*\Z")
_SPLIT_DIRECTIVE = re.compile(rb"#\s*(?:/\*|(?:define|undef)\s+\w+\\\r?\n)")
_CALL_SCOPES = frozenset({"translation_unit", "function_definition", "compound_statement"})


@dataclass(frozen=True)
class _Macro:
    parameters: tuple[str, ...] | None
    body: str
    forward: str | None = field(compare=False)
    pattern: re.Pattern[str] = field(compare=False, repr=False)
    parameter: re.Pattern[str] | None = field(compare=False, repr=False)


@dataclass(frozen=True)
class MacroSignature:
    name: str
    wrapper: str
    source_alias: str
    declaration: Node


class DeclarationMacros:
    """Consult in-root quoted includes; never select conditional definitions."""

    def __init__(self, root: Node, path: str, headers: HeaderSources) -> None:
        self._headers = headers
        self._macros: dict[str, tuple[_Macro | None, int]] = {}
        self._definition_counts: dict[str, int] = {}
        self._opaque_objects: set[str] = set()
        self._object_macros: set[str] = set()
        self._function_macros: set[str] = set()
        self._visited: set[Path] = set()
        self._conditional_names: set[str] | None = None
        self._root, self._path = root, Path(path)
        self._loaded = False

    def _load(self) -> None:
        if not self._loaded:
            self._collect(self._root, self._path, 0, 0)
            self._loaded = True

    def _collect(self, root: Node, path: Path, position: int, depth: int) -> None:
        if depth > 16 or len(self._visited) >= 128:
            return
        resolved = self._headers.resolve(path)
        if resolved is None or resolved in self._visited:
            return
        if self._macros:
            first = next((n for n in root.named_children if n.type != "comment"), None)
            if first is not None and _include_guard(first):
                guard = first.child_by_field_name("name")
                if guard is not None and node_text(guard) in self._macros:
                    return
        self._visited.add(resolved)
        source = root.text or b""
        if _SPLIT_DIRECTIVE.search(source):
            # A spliced name or leading comment can split a directive across AST nodes.
            for token in _TOKENS.finditer(source):
                if _SPLIT_DIRECTIVE.search(token[0]):
                    match = re.match(rb"\s*#\s*(?:define|undef)\s+(\w+)", _directive_text(token[0]))
                    if match:
                        self._opaque_objects.add(match[1].decode())
        conditions = self._headers.conditions(root, path)
        unproven = range(_first_error(root), root.end_byte)
        for node in self._headers.directives(root, path):
            name = node.child_by_field_name("name")
            if name is not None and node.start_byte in unproven:
                self._opaque_objects.add(node_text(name))
            at = node.start_byte if depth == 0 else position
            self._collect_directive(node, path, at, depth, conditions=conditions)

    def _collect_directive(
        self,
        node: Node,
        path: Path,
        position: int,
        depth: int,
        *,
        conditions: dict[int, bool],
    ) -> None:
        if node.type in {"preproc_def", "preproc_function_def", "preproc_call"}:
            self._record_definition(node, position, conditions)
        elif node.type == "preproc_include" and not _conditional(node, conditions):
            self._include(node, path, position, depth)

    def _record_definition(self, node: Node, position: int, conditions: dict[int, bool]) -> None:
        if node.type == "preproc_call":
            undef = _undef_name(node)
            if undef is not None:
                self._record(undef, None, position)
            return
        name = node.child_by_field_name("name")
        if name is None:
            return
        value = node.child_by_field_name("value")
        params = node.child_by_field_name("parameters")
        (self._object_macros if params is None else self._function_macros).add(node_text(name))
        macro = _macro(
            node_text(name),
            params,
            re.sub(r"\\\r?\n", "", node_text(value)) if value is not None else "",
        )
        self._record(
            node_text(name),
            None if _conditional(node, conditions) else macro,
            position,
        )

    def _record(self, name: str, macro: _Macro | None, position: int) -> None:
        self._definition_counts[name] = self._definition_counts.get(name, 0) + 1
        previous = self._macros.get(name)
        if previous is not None:
            position = min(position, previous[1])
            if previous[0] != macro:
                macro = None
        self._macros[name] = macro, position

    def _include(self, node: Node, path: Path, position: int, depth: int) -> None:
        included = self._headers.include(node, path)
        if included is not None:
            target, root = included
            self._collect(root, target, position, depth + 1)

    def expand_object(self, name: str, position: int) -> str | None:
        """Expand one unconditional, uniquely defined object signature within byte bounds."""
        self._load()
        if name not in self._object_macros:
            return None
        text = name
        for _ in range(16):
            expanded = self._object_round(text, position)
            if expanded is None:
                return None
            text = expanded
            if not any(word in self._macros for word in re.findall(r"[A-Za-z_]\w*", text)):
                return text
        return None

    def _object_body(self, name: str, position: int) -> str | None:
        macro, at = self._macros[name]
        if (
            macro is None
            or name in self._opaque_objects
            or at >= position
            or self._definition_counts[name] != 1
        ):
            return None
        if macro.parameters is not None or len(macro.body.encode()) > 16_384:
            return None
        body = _directive_text(macro.body.encode()).decode()
        if any(token in body for token in ("#", '"', "'", "...", "{", "}", ";")):
            return None
        return body

    def _object_round(self, text: str, position: int) -> str | None:
        for name in dict.fromkeys(re.findall(r"[A-Za-z_]\w*", text)):
            if name not in self._macros:
                continue
            body = self._object_body(name, position)
            if body is None:
                return None
            pattern = re.compile(rf"\b{re.escape(name)}\b")
            count = len(pattern.findall(text))
            size = len(text.encode()) + count * (len(body.encode()) - len(name.encode()))
            if size > 16_384:
                return None
            text = pattern.sub(lambda _, replacement=body: replacement, text)
        return text

    def blocks_grouped_call(self, site: Node, name: str) -> bool:
        """An object-like macro can replace a name inside parentheses."""
        self._load()
        if self._conditional_names is None:
            self._conditional_names = self._conditional_header_macros()
        return (
            name in self._opaque_objects
            or name in self._conditional_names
            or (name in self._object_macros and self._macros[name][1] < site.start_byte)
            or self.blocks_forwarding(site, name)
        )

    def forwarded_call(self, name: str, site: Node) -> str | None:
        """Resolve one argument-preserving wrapper at its physical invocation."""
        self._load()
        macro, position = self._macros.get(name, (None, 0))
        if (
            macro is None
            or macro.forward is None
            or position >= site.start_byte
            or self._definition_counts[name] != 1
            or name in self._opaque_objects
            or macro.forward in self._opaque_objects
            or macro.forward in self._macros
        ):
            return None
        language = self._headers.parser.language
        if language is None or language.id_for_node_kind(macro.forward, False) is not None:
            return None
        if self._conditional_names is None:
            self._conditional_names = self._conditional_header_macros()
        if name in self._conditional_names or macro.forward in self._conditional_names:
            return None
        args = site.child_by_field_name("arguments")
        if args is None or macro.parameters is None:
            return None
        arity = sum(child.type != "comment" for child in args.named_children)
        return macro.forward if arity == len(macro.parameters) else None

    def blocks_forwarding(self, site: Node, target: str) -> bool:
        """Require a live invocation and exclude calls through a data declaration."""
        child = site
        while (parent := child.parent) is not None:
            if _disabled_arm(parent, child):
                return True
            if parent.type == "argument_list" and self._opaque_wrapper(parent, site.start_byte):
                return True
            child = parent
        declaration = lexical_declaration(
            site,
            target,
            scopes=_CALL_SCOPES,
            declarations=(("init_declarator", "declarator"), ("declaration", "declarator")),
        )
        if declaration is None or function_prototype_name(declaration) is not None:
            return False
        # Leave local declarations to guard_call so it retains lexical binding evidence.
        owner = declaration.parent
        while owner is not None and owner.type not in _CALL_SCOPES:
            owner = owner.parent
        return owner is not None and owner.type == "translation_unit"

    def _opaque_wrapper(self, arguments: Node, position: int) -> bool:
        """An outer macro can discard, stringify or paste its argument."""
        call = arguments.parent
        function = call.child_by_field_name("function") if call is not None else None
        if function is None or function.type != "identifier":
            return False
        name = node_text(function)
        if self._conditional_names and name in self._conditional_names:
            return True
        entry = self._macros.get(name)
        if entry is None or entry[1] >= position:
            return False
        macro = entry[0]
        if macro is None:
            return True
        if macro.forward is not None:
            return macro.forward in self._macros
        body = macro.body.strip()
        if body.startswith("(") and body.endswith(")"):
            body = body[1:-1].strip()
        return macro.parameters != (body,)

    def _conditional_header_macros(self) -> set[str]:
        """A skipped conditional include can invalidate a wrapper or its target."""
        names = set()
        for path in map(Path, self._headers.included_files(str(self._path))):
            if path in self._visited or (root := self._headers.get(path)) is None:
                continue
            for directive in self._headers.directives(root, path):
                name = directive.child_by_field_name("name")
                if name is not None:
                    names.add(node_text(name))
                elif directive.type == "preproc_call" and (undef := _undef_name(directive)):
                    names.add(undef)
        return names

    def wrapper(self, node: Node) -> tuple[str, str] | None:
        """Recognize untyped wrappers even when their macro headers are unavailable."""
        candidate = _wrapper_candidate(node)
        if candidate is None:
            return None
        wrapper, alias, unambiguous = candidate
        self._load()
        entry = self._macros.get(wrapper)
        if entry is not None and entry[1] <= node.start_byte:
            return wrapper, alias
        alias_entry = self._macros.get(alias)
        if alias in {
            "void",
            "int",
            "char",
            "float",
            "double",
            "short",
            "long",
            "unsigned",
            "signed",
        }:
            return None
        if (
            alias_entry is not None
            and alias_entry[1] <= node.start_byte
            and alias in self._object_macros
            and alias not in self._function_macros
        ):
            return None
        if unambiguous:
            return wrapper, alias
        return None

    def parameter_declaration(self, node: Node) -> Node | None:
        """Expand an ordinary function's object-like parameter-list macro."""
        candidate = _wrapper_candidate(node)
        if candidate is None or self.wrapper(node) is not None:
            return None
        name, alias, _ = candidate
        expanded = self._expand(alias, node.start_byte)
        if expanded is None or expanded == alias:
            return None
        function = _expanded_function(self._headers.parser, f"void {name}({expanded})")
        return function[0] if function is not None else None

    def signature(self, node: Node) -> MacroSignature | None:
        """Verify the expanded declaration, including object-like macro aliases."""
        candidate = self.wrapper(node)
        if candidate is None:
            return None
        wrapper, alias = candidate
        original = f"{wrapper}({alias})"
        expanded = self._expand(original, node.start_byte)
        if expanded is None or expanded == original:
            return None
        function = _expanded_function(self._headers.parser, expanded)
        if function is None:
            return None
        declaration, name = function
        return MacroSignature(name, wrapper, alias, declaration)

    def _expand(self, text: str, position: int) -> str | None:
        if len(text) > 16_384 or _unsupported_expansion(text):
            return None
        for _ in range(16):
            previous = text
            expanded = self._expand_round(text, position)
            if expanded is None:
                return None
            text = expanded
            if text == previous:
                return text
        return None

    def _expand_round(self, text: str, position: int) -> str | None:
        for name in dict.fromkeys(re.findall(r"[A-Za-z_]\w*", text)):
            entry = self._macros.get(name)
            if entry is None:
                continue
            macro, at = entry
            if macro is None or at > position or _unsupported_expansion(macro.body):
                continue
            expanded = _replace_macro(text, name, macro)
            if expanded is None:
                return None
            text = expanded
        text = _paste_tokens(text)
        return None if "#" in text else text


def _undef_name(node: Node) -> str | None:
    """Preserve the name spelling recorded by tree-sitter, including UTF-8."""
    undef = re.match(rb"\s*#\s*undef\s+(\S+)", _directive_text(node.text or b""))
    return undef[1].decode("utf-8", errors="replace") if undef is not None else None


def _paste_tokens(text: str) -> str:
    """Trim only token-paste boundaries without rescanning whitespace runs."""
    parts = text.split("##")
    if len(parts) == 1:
        return text
    return parts[0].rstrip() + "".join(part.strip() for part in parts[1:-1]) + parts[-1].lstrip()


def _wrapper_candidate(node: Node) -> tuple[str, str, bool] | None:
    declarator = node.child_by_field_name("declarator")
    type_node = node.child_by_field_name("type")
    if declarator is None:
        return None
    if declarator.type == "parenthesized_declarator" and type_node is not None:
        if any(child.type == "function_declarator" for child in walk_owned(declarator)):
            return None
        arguments = declarator.named_children
        wrapper = node_text(type_node)
        unambiguous = True
    elif declarator.type == "function_declarator":
        parts = _typed_wrapper(declarator)
        if parts is None:
            return None
        wrapper, arguments = parts
        unambiguous = False
    else:
        return None
    alias = _single_argument(arguments)
    return (wrapper, alias, unambiguous) if alias is not None else None


def _typed_wrapper(declarator: Node) -> tuple[str, list[Node]] | None:
    name = declarator.child_by_field_name("declarator")
    params = declarator.child_by_field_name("parameters")
    if name is None or params is None:
        return None
    return node_text(name), params.named_children


def _single_argument(arguments: list[Node]) -> str | None:
    if len(arguments) != 1:
        return None
    argument_type = arguments[0].child_by_field_name("type")
    if argument_type is not None and argument_type.type != "type_identifier":
        return None
    alias = node_text(arguments[0]).strip()
    return alias if _IDENTIFIER.fullmatch(alias) else None


def _expanded_function(parser: Parser, expanded: str) -> tuple[Node, str] | None:
    root = parser.parse((expanded + " {}").encode()).root_node
    if root.has_error or len(root.named_children) != 1:
        return None
    function = root.named_children[0]
    if function.type != "function_definition":
        return None
    declaration = function.child_by_field_name("declarator")
    if declaration is None or not any(
        child.type == "function_declarator" for child in walk_owned(declaration)
    ):
        return None
    while declaration is not None and declaration.type not in {
        "identifier",
        "qualified_identifier",
    }:
        declaration = declaration.child_by_field_name("declarator")
    return (function, node_text(declaration)) if declaration is not None else None


def _unsupported_expansion(text: str) -> bool:
    return any(token in text for token in ('"', "'", "..."))


def _macro(name: str, parameters: Node | None, body: str) -> _Macro:
    params = tuple(node_text(child) for child in parameters.named_children) if parameters else None
    pattern, parameter = _macro_patterns(name, params)
    forward = None
    if (
        parameters is not None
        and params is not None
        and not parameters.has_error
        and b"..." not in (parameters.text or b"")
    ):
        forward = _forwarding_target(params, body)
    return _Macro(params, body, forward, pattern, parameter)


def _forwarding_target(params: tuple[str, ...], body: str) -> str | None:
    """Accept only target(a, b) with exactly the wrapper's distinct formal parameters."""
    if len(body) > 16_384 or len(set(params)) != len(params):
        return None
    match = re.fullmatch(r"\s*([A-Za-z_]\w*)\s*\(([^()]*)\)\s*", body)
    if match is None or match[1] in params:
        return None
    arguments = tuple(arg.strip() for arg in match[2].split(",")) if match[2].strip() else ()
    return match[1] if arguments == params else None


@lru_cache(maxsize=16384)
def _macro_patterns(
    name: str, params: tuple[str, ...] | None
) -> tuple[re.Pattern[str], re.Pattern[str] | None]:
    pattern = rf"\b{re.escape(name)}\b"
    if params is not None:
        pattern += r"\s*\(\s*([A-Za-z_]\w*)\s*\)"
    parameter = re.compile(rf"\b{re.escape(params[0])}\b") if params and len(params) == 1 else None
    return re.compile(pattern), parameter


def _replace_macro(text: str, name: str, macro: _Macro) -> str | None:
    if len(macro.body) > 16_384:
        return None
    if macro.parameters is not None and macro.parameter is None:
        return text
    matches = list(macro.pattern.finditer(text))
    size = len(text)
    for match in matches:
        size += _replacement_size(macro, match) - len(match[0])
        if size > 16_384:
            return None
    return macro.pattern.sub(
        lambda match: (
            macro.parameter.sub(lambda _: match[1], macro.body)
            if macro.parameter is not None
            else macro.body
        ),
        text,
    )


def _replacement_size(macro: _Macro, match: re.Match[str]) -> int:
    if macro.parameter is None:
        return len(macro.body)
    return len(macro.body) + sum(
        len(match[1]) - len(parameter[0]) for parameter in macro.parameter.finditer(macro.body)
    )


def _disabled_arm(parent: Node, child: Node) -> bool:
    """Recognize literal zero without guessing a configuration for feature tests."""
    if parent.type not in {"preproc_if", "preproc_elif"}:
        return False
    condition = parent.child_by_field_name("condition")
    while condition is not None and condition.type == "parenthesized_expression":
        condition = condition.named_child(0)
    return (
        condition is not None
        and condition.text == b"0"
        and parent.child_by_field_name("alternative") != child
    )


def _conditional(node: Node, cache: dict[int, bool] | None = None) -> bool:
    cache = {} if cache is None else cache
    ancestors = []
    parent = node.parent
    while parent is not None and parent.id not in cache:
        ancestors.append(parent)
        parent = parent.parent
    conditional = cache.get(parent.id, False) if parent is not None else False
    for ancestor in reversed(ancestors):
        conditional = conditional or (
            ancestor.type
            in {
                "preproc_if",
                "preproc_ifdef",
                "preproc_else",
                "preproc_elif",
                "preproc_elifdef",
            }
            and not _include_guard(ancestor)
        )
        cache[ancestor.id] = conditional
    return conditional


def _include_guard(node: Node) -> bool:
    if node.type != "preproc_ifdef" or not node_text(node).lstrip().startswith("#ifndef"):
        return False
    if node.parent is None or node.parent.type != "translation_unit":
        return False
    name = node.child_by_field_name("name")
    if name is None or _has_alternative(node):
        return False
    declarations = [child for child in node.parent.named_children if child.type != "comment"]
    return declarations == [node] and _defines(node, node_text(name))


def _has_alternative(node: Node) -> bool:
    return any(
        child.type in {"preproc_else", "preproc_elif", "preproc_elifdef"}
        for child in node.named_children
    )


def _defines(node: Node, name: str) -> bool:
    return any(
        child.type == "preproc_def" and node_text(child_name) == name
        for child in node.named_children
        if (child_name := child.child_by_field_name("name")) is not None
    )


def _first_error(root: Node) -> int:
    """Do not prove a definition unconditional after syntax lost its source context."""
    pending = [root]
    while pending:
        node = pending.pop()
        if node.is_error or node.is_missing:
            return node.start_byte
        pending.extend(
            reversed([child for child in node.children if child.has_error or child.is_missing])
        )
    return root.end_byte
