"""Local Rust macros can consume tokens that look like Verus declarations."""

from pathlib import Path

import pytest

from tests.contract_helpers import clauses, parse_clauses
from trailmark.parsers.rust.parser import RustParser, parse_syntax_roots
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast

_LOCAL = "macro_rules! verus { ($($t:tt)*) => {} }\n"
_SKIP = _LOCAL.replace("! verus", "! skip")
_HIDDEN = "verus! { fn run(x:int) requires x > 0, {} fn ghost() {} }\n"
_VISIBLE = "verus! { pub fn keep() -> i32 requires true, { 7 } }\n"


@pytest.mark.parametrize(
    "invocation",
    [
        _LOCAL + _HIDDEN,
        _LOCAL.rstrip() + _HIDDEN,
        _SKIP.rstrip() + "use skip as verus;\n" + _HIDDEN,
        _LOCAL.replace("! verus", "! r#verus") + _HIDDEN,
        _SKIP + "use skip as verus;\n" + _HIDDEN,
        _SKIP + _HIDDEN + "use skip as verus;\n",
        _LOCAL + "use verus as local;\n" + _HIDDEN.replace("verus!", "local!"),
    ],
)
def test_discarded_macro_tokens_leave_the_real_rust_call(tmp_path: Path, invocation: str) -> None:
    path = tmp_path / "app.rs"
    source = invocation + 'fn run()->i32{7}\nfn main(){let x=run();println!("{}",x);}\n'
    graph = parse_clauses(path, source)
    assert not graph.annotations
    assert "app:ghost" not in graph.nodes
    assert [n.id for n in graph.nodes.values() if n.name == "run"] == ["app:run"]
    assert graph.nodes["app:run"].location.start_line == invocation.count("\n") + 1
    assert len(parse_syntax_roots(path.read_bytes(), str(path))) == 1
    q = QueryEngine.from_directory(str(tmp_path), language="rust", strict=True)
    assert [tag["node_id"] for tag in q.attack_surface()] == ["app:main"]
    [site] = q.call_sites("app:main")
    assert site["syntax"] == "run()"
    assert site["bindings"] == [{"target_id": "app:run", "confidence": "certain"}]


@pytest.mark.parametrize(
    "source",
    [
        "use vstd::prelude::*;\n" + _VISIBLE + _LOCAL + _HIDDEN,
        "use vstd::prelude::verus as v;\n"
        + _VISIBLE.replace("verus!", "v!")
        + _LOCAL.replace("! verus", "! v")
        + _HIDDEN.replace("verus!", "v!"),
        _LOCAL + "vstd::prelude::" + _VISIBLE + _HIDDEN,
        "use vstd::prelude::*;\nuse verus as v;\n"
        + _LOCAL
        + _VISIBLE.replace("verus!", "v!")
        + _HIDDEN,
        _LOCAL + "use vstd::prelude::verus as v;\n" + _VISIBLE.replace("verus!", "v!") + _HIDDEN,
        _LOCAL.replace("! verus", "! vstd")
        + "use vstd::prelude::{verus as v};\n"
        + _VISIBLE.replace("verus!", "v!"),
        "use std::mem::drop as verus;\nuse vstd::prelude::*;\n" + _VISIBLE,
    ],
)
def test_macro_order_preserves_real_verus_clauses(tmp_path: Path, source: str) -> None:
    path = tmp_path / "ordered.rs"
    graph = parse_clauses(path, source)
    assert set(graph.annotations) == {"ordered:keep"}
    assert clauses(graph, "ordered:keep") == [("precondition", None, "requires true,")]
    assert {"ordered:run", "ordered:ghost"}.isdisjoint(graph.nodes)
    assert len(parse_syntax_roots(path.read_bytes(), str(path))) == 2


@pytest.mark.parametrize(
    "path",
    [
        "::verus as checked",
        "{::verus as checked}",
        "::{verus as checked}",
        "{::{verus as checked}}",
    ],
)
def test_absolute_import_skips_the_local_macro(tmp_path: Path, path: str) -> None:
    source = (
        "use vstd::prelude::verus;\nmod item {\n"
        + _LOCAL
        + f"use {path};\n"
        + _VISIBLE.replace("verus!", "checked!")
        + _HIDDEN
        + "}\n"
    )
    file = tmp_path / "app.rs"
    graph = parse_clauses(file, source)
    assert set(graph.annotations) == {"app.item:keep"}
    assert clauses(graph, "app.item:keep") == [("precondition", None, "requires true,")]
    assert not any(n.name in {"run", "ghost"} for n in graph.nodes.values())
    assert len(parse_syntax_roots(file.read_bytes(), str(file))) == 2


def test_constant_block_shadowing_ends_at_the_closing_brace() -> None:
    source = ("const _: () = { " + _LOCAL + _HIDDEN + " };\n" + _VISIBLE).encode()
    roots = parse_syntax_roots(source, "constants.rs")
    assert [root.start_byte for root in roots[1:]] == [source.index(b"verus! { pub")]


def test_verus_textual_scope_reaches_children_but_ends_at_module_boundary(tmp_path: Path) -> None:
    path = tmp_path / "nested.rs"
    source = (
        "mod outer {\nmod before {use vstd::prelude::verus;\n"
        + _VISIBLE
        + "}\n"
        + _LOCAL
        + "mod after { mod inner {\n"
        + _HIDDEN
        + "} }\n}\nmod other { use vstd::prelude::verus;\n"
        + _VISIBLE
        + "}\n"
    )
    graph = parse_clauses(path, source)
    assert set(graph.annotations) == {"nested.outer.before:keep", "nested.other:keep"}
    assert not any(n.name in {"run", "ghost"} for n in graph.nodes.values())
    assert len(parse_syntax_roots(path.read_bytes(), str(path))) == 3


def test_verus_shadowing_is_file_local(tmp_path: Path) -> None:
    parser = RustParser()
    path = tmp_path / "app.rs"
    path.write_text(_LOCAL + _HIDDEN)
    assert "app:run" not in parser.parse_file(str(path)).nodes
    path.write_text("use vstd::prelude::*;\n" + _VISIBLE)
    assert "app:keep" in parser.parse_file(str(path)).nodes
