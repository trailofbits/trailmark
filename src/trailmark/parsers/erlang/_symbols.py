"""Cache Erlang import/export declarations for a single parse operation."""

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from tree_sitter import Node


@dataclass(frozen=True)
class Symbols:
    exports: frozenset[str]
    imports: dict[str, str]
    module_end: int | None
    unconditional_exports: frozenset[str]


_CURRENT: ContextVar[Symbols | None] = ContextVar("_ERLANG_SYMBOLS", default=None)


@contextmanager
def module_symbols(root: Node) -> Generator[None]:
    exports: set[str] = set()
    imports = {}
    module_end = None
    ambiguous = False
    unconditional = set()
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
        elif form.type == "export_attribute":
            names = {function_arity(fa) for fa in form.children_by_field_name("funs")}
            exports.update(names)
            if not depth and not form.has_error:
                unconditional.update(names)
        elif form.type == "import_attribute":
            module = form.child_by_field_name("module")
            if module is not None and module.text:
                for fa in form.children_by_field_name("funs"):
                    name = function_arity(fa)
                    imports[name] = f"{module.text.decode()}:{name}"
    token = _CURRENT.set(
        Symbols(
            frozenset(exports), imports, None if ambiguous else module_end, frozenset(unconditional)
        )
    )
    try:
        yield
    finally:
        _CURRENT.reset(token)


def function_arity(node: Node) -> str:
    function = node.child_by_field_name("fun")
    arity = node.child_by_field_name("arity")
    if function is None or arity is None:
        return ""
    return f"{(function.text or b'').decode()}/{(arity.text or b'').decode().removeprefix('/')}"


def exported(name: str) -> bool:
    symbols = _CURRENT.get()
    return symbols is not None and name in symbols.exports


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
