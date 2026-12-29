"""Cache Erlang import/export declarations for a single parse operation."""

import re
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from tree_sitter import Node

from trailmark._erlang_atoms import ERLANG_RAISES, erlang_atom
from trailmark.parsers._common import node_text


@dataclass(frozen=True)
class Symbols:
    exports: frozenset[str]
    implicit_exports: frozenset[str]
    imports: dict[str, str]
    module_end: int | None
    unconditional_exports: frozenset[str]
    shadowed: frozenset[str]


_CURRENT: ContextVar[Symbols | None] = ContextVar("_ERLANG_SYMBOLS", default=None)


def _exports_all(form: Node) -> bool:
    """OTP flattens option lists. Tuple arguments are not additional options."""
    pending = list(form.children_by_field_name("options"))
    while pending:
        option = pending.pop()
        if option.type in {"list", "pipe", "paren_expr"}:
            pending.extend(option.named_children)
        elif option.type == "atom" and erlang_atom(node_text(option)) == "export_all":
            return True
    return False


@contextmanager
def module_symbols(root: Node, clause_name: Callable[[Node], str]) -> Generator[None]:
    exports: set[str] = set()
    definitions = set()
    export_all = False
    imports = {}
    module_end = None
    ambiguous = False
    unconditional = set()
    shadowed = set()
    depth = 0
    for form in root.named_children:
        if form.type in {"pp_if", "pp_ifdef", "pp_ifndef"}:
            depth += 1
        elif form.type == "pp_endif":
            depth = max(0, depth - 1)
        elif form.type == "module_attribute":
            name = form.child_by_field_name("name")
            if (
                depth
                or module_end is not None
                or form.has_error
                or name is None
                or name.type != "atom"
            ):
                ambiguous = True
            module_end = form.end_byte
        elif form.type in {"pp_define", "pp_undef"}:
            lhs = form.child_by_field_name("lhs") or form
            name = lhs.child_by_field_name("name")
            if name is not None and name.text == b"MODULE":
                ambiguous = True
        elif form.type == "compile_options_attribute" and not depth and not form.has_error:
            export_all |= _exports_all(form)
        elif form.type == "fun_decl" and (clause := form.child_by_field_name("clause")):
            name_arity = clause_name(clause)
            if not depth and not form.has_error:
                definitions.add(name_arity)
            if name_arity in ERLANG_RAISES:
                shadowed.add(name_arity)
        elif form.type == "export_attribute":
            names = {function_arity(fa) for fa in form.children_by_field_name("funs")}
            exports.update(names)
            if not depth and not form.has_error:
                unconditional.update(names)
        elif form.type == "import_attribute":
            module = form.child_by_field_name("module")
            if module is not None and module.text:
                module_name = erlang_atom(node_text(module))
                for fa in form.children_by_field_name("funs"):
                    name = function_arity(fa)
                    imports[name] = f"{module_name}:{name}"
    implicit = definitions if export_all else set()
    token = _CURRENT.set(
        Symbols(
            frozenset(exports),
            frozenset(implicit - exports),
            imports,
            None if ambiguous else module_end,
            frozenset(unconditional | implicit),
            frozenset(shadowed),
        )
    )
    try:
        yield
    finally:
        _CURRENT.reset(token)


def function_arity(node: Node) -> str:
    function = node.child_by_field_name("fun")
    arity = node.child_by_field_name("arity")
    value = arity.child_by_field_name("value") if arity else None
    if node.has_error or function is None or value is None or value.type != "integer":
        return ""
    # An arity may include whitespace, a comment after '/', or a non-decimal literal.
    text = node_text(value)
    match = re.fullmatch(r"(?:([2-9]|[12][0-9]|3[0-6])#)?([0-9A-Za-z](?:_?[0-9A-Za-z])*)", text)
    if not match:
        return ""
    # At most 255 arguments, even in binary. Avoid converting unbounded source integers.
    digits = match[2].replace("_", "").lstrip("0") or "0"
    if len(digits) > 8:
        return ""
    try:
        count = int(digits, int(match[1] or "10"))
    except ValueError:
        return ""
    return f"{erlang_atom(node_text(function))}/{count}" if count <= 255 else ""


def raises(name: str) -> bool:
    """An exact local or imported declaration can shadow a built-in function."""
    if name not in ERLANG_RAISES:
        return False
    symbols = _CURRENT.get()
    return symbols is None or (name not in symbols.shadowed and name not in symbols.imports)


def export_attributes(name: str) -> tuple[tuple[str, bool], ...]:
    symbols = _CURRENT.get()
    if symbols and name in symbols.implicit_exports:
        return (("erlang_exported", True), ("erlang_export_all", True))
    return (("erlang_exported", symbols is not None and name in symbols.exports),)


def module_export(name: str, position: int) -> bool:
    """A ?MODULE call is remote, so the exact arity must also be exported."""
    symbols = _CURRENT.get()
    return (
        symbols is not None
        and symbols.module_end is not None
        and symbols.module_end <= position
        and name in symbols.unconditional_exports
    )


def imported(name: str) -> str | None:
    symbols = _CURRENT.get()
    return symbols.imports.get(name) if symbols is not None else None
