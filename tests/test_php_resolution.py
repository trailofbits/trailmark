"""PHP name lookup at the call site, including cross-file declaration collisions."""

from pathlib import Path

import pytest

from trailmark.models import EdgeKind, NodeOrigin
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


@pytest.mark.parametrize("language", ["php", "auto"])
@pytest.mark.parametrize("split", [False, True])
def test_php_static_calls_keep_their_spelling_owner_and_span(
    tmp_path: Path, split: bool, language: str
) -> None:
    prelude = "<?php\nnamespace Demo;\n"
    definition = "class Format { public static function make() {} }\n"
    if split:
        (tmp_path / "Format.php").write_text(prelude + definition)
    path = tmp_path / "Reader.php"
    text = (
        prelude
        + ("" if split else definition)
        + r"""class Other { static function make() {} }
function render() {
    Format::make();
    \Demo\Format::make();
    namespace\format::MAKE();
}
"""
    )
    path.write_text(text)
    graph = parse_directory(str(tmp_path), language, strict=True)
    target = ("Format" if split else "Reader") + ":Demo.Format.make"
    caller = "Reader:Demo.render"
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert [(e.source_id, e.target_id) for e in calls] == [(caller, target)] * 3
    engine = QueryEngine.from_graph(graph)
    sites = engine.call_sites(caller)
    assert [s["syntax"] for s in sites] == [
        "Format::make()",
        r"\Demo\Format::make()",
        r"namespace\format::MAKE()",
    ]
    for edge, site in zip(calls, sites, strict=True):
        assert site["caller_id"] == caller
        assert site["bindings"] == [{"target_id": target, "confidence": "inferred"}]
        location = site["location"]
        assert location["file_path"] == str(path)
        assert edge.location is not None
        assert edge.location.start_line == location["start_line"] == location["end_line"]
        line = text.splitlines()[location["start_line"] - 1]
        assert line[location["start_col"] : location["end_col"]] == site["syntax"]
    restored = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    assert restored.call_sites(caller) == sites
    assert {s["id"] for s in sites} == {
        r["call_site_id"] for r in restored.caller_inventory(target)["incoming"]
    }


def test_php_functions_prefer_import_then_namespace_then_global(tmp_path: Path) -> None:
    (tmp_path / "Titles.php").write_text(r"""<?php
namespace { function title() {} function label() {} function fallback() {} function missing() {} }
namespace Demo { function Label() {} }
namespace Other { function heading() {} function Subtitle() {} }
""")
    (tmp_path / "Reader.php").write_text(r"""<?php
namespace Demo;
use function Other\heading as title, Other\Subtitle as sub;
use function NotSelected\missing;
function render() {
    title(); TITLE(); sub(); label(); Label(); \label(); fallback(); missing();
}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="php", strict=True)
    sites = engine.call_sites("Reader:Demo.render")
    assert [s["bindings"][0]["target_id"] for s in sites] == [
        "Titles:Other.heading",
        "Titles:Other.heading",
        "Titles:Other.Subtitle",
        "Titles:Demo.Label",
        "Titles:Demo.Label",
        "Titles:label",
        "Titles:fallback",
        "proxy.unresolved:Reader:NotSelected.missing",
    ]


@pytest.mark.parametrize("braced", [False, True])
def test_php_imports_are_scoped_by_block_and_position(tmp_path: Path, braced: bool) -> None:
    (tmp_path / "Defs.php").write_text(r"""<?php
namespace { function title() {} }
namespace Lib { function describe() {} class Text { static function label() {} } }
namespace Next { function alt() {} }
""")
    blocks = [
        r"""title();
use Lib\{Text as T, function describe as title, const D};
use Lib as L;
title(); T::label(); L\describe(); L\Text::label();""",
        r"""title(); use function Next\{alt as title}; title();""",
    ]
    path = tmp_path / "Reader.php"
    path.write_text(
        "<?php\n"
        + "\n".join(f"namespace A {{ {s} }}" if braced else f"namespace A; {s}" for s in blocks)
    )
    graph = parse_directory(str(tmp_path), "auto", strict=True)
    assert graph.dependencies == ["Lib", "Next"]
    engine = QueryEngine.from_graph(graph)
    assert [s["bindings"][0]["target_id"] for s in engine.call_sites("Reader:<script>")] == [
        "Defs:title",
        "Defs:Lib.describe",
        "Defs:Lib.Text.label",
        "Defs:Lib.describe",
        "Defs:Lib.Text.label",
        "Defs:title",
        "Defs:Next.alt",
    ]


def test_php_named_base_can_have_the_same_name_as_a_namespace(tmp_path: Path) -> None:
    (tmp_path / "Base.php").write_text(r"""<?php namespace Lib;
class Expr { protected function visit() {} }
interface Printable {}
""")
    (tmp_path / "Child.php").write_text(r"""<?php namespace Lib\Expr;
use Lib\Expr;
class Call extends Expr implements \Lib\Printable {
    function inspect() { parent::VISIT(); }
}
""")
    graph = parse_directory(str(tmp_path), "php", strict=True)
    assert {
        (e.kind, e.target_id)
        for e in graph.edges
        if e.kind in {EdgeKind.INHERITS, EdgeKind.IMPLEMENTS, EdgeKind.CALLS}
    } == {
        (EdgeKind.INHERITS, "Base:Lib.Expr"),
        (EdgeKind.IMPLEMENTS, "Base:Lib.Printable"),
        (EdgeKind.CALLS, "Base:Lib.Expr.visit"),
    }


def test_php_ambiguous_declarations_never_select_an_accidental_local_match(tmp_path: Path) -> None:
    (tmp_path / "Other.php").write_text(r"""<?php
namespace { function title() {} }
namespace Demo { function TITLE() {} class formatter {} }
""")
    (tmp_path / "Reader.php").write_text(r"""<?php namespace Demo;
function title() {}
class Formatter { static function show() {} }
class F { static function make() {} static function MAKE() {} }
function render() { title(); Formatter::show(); F::make(); }
""")
    graph = parse_directory(str(tmp_path), "php", strict=True)
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert len(calls) == 3
    assert all(graph.nodes[e.target_id].origin == NodeOrigin.PROXY for e in calls)


def test_php_scoped_calls_require_a_literal_eligible_method(tmp_path: Path) -> None:
    path = tmp_path / "Reader.php"
    path.write_text(r"""<?php namespace Demo;
class F {
    static function make() {}
    private static function hidden() {}
    function instance() {}
    function run($receiver, $name) {
        static::make(); $receiver::make(); F::$name(); F::{make}(); self::{make}();
    }
}
function test() { F::hidden(); F::instance(); \F::make(); }
""")
    graph = parse_file(str(path), strict=True)
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert len(calls) == 8
    assert all(graph.nodes[e.target_id].origin == NodeOrigin.PROXY for e in calls)
