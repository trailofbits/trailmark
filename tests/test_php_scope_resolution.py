"""PHP method access depends on lexical class scope and the available instance."""

from pathlib import Path

import pytest

from trailmark.analysis._callable_references import discover_callable_references
from trailmark.models import EdgeConfidence, EdgeKind, NodeKind, NodeOrigin
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


@pytest.mark.parametrize("language", ["php", "auto"])
def test_php_direct_base_calls_observe_visibility_and_instance_scope(
    tmp_path: Path, language: str
) -> None:
    (tmp_path / "Base.php").write_text(r"""<?php namespace Lib;
interface Label {}
class Base {
    public function read() {}
    protected static function format() {}
    private static function hidden() {}
}
""")
    child = tmp_path / "Child.php"
    child.write_text(r"""<?php namespace App;
use Lib\Base as B;
class Child extends B implements \Lib\Label {
    private function local() {}
    function run() {
        parent::READ(); B::read(); B::format(); parent::hidden(); self::LOCAL(); Child::local();
    }
    static function stat() { parent::read(); B::read(); self::local(); parent::format(); }
}
function outside() { B::read(); B::format(); }
""")
    graph = parse_directory(str(tmp_path), language, strict=True)
    relations = [e for e in graph.edges if e.kind in {EdgeKind.INHERITS, EdgeKind.IMPLEMENTS}]
    assert {e.target_id for e in relations} == {"Base:Lib.Base", "Base:Lib.Label"}
    for edge in relations:
        assert edge.confidence == EdgeConfidence.INFERRED
        assert edge.location and edge.location.start_line == 3
        line = child.read_text().splitlines()[2]
        assert line[edge.location.start_col : edge.location.end_col] in {"B", r"\Lib\Label"}
    engine = QueryEngine.from_graph(graph)

    def targets(owner: str) -> list[str | None]:
        result = []
        for site in engine.call_sites("Child:App." + owner):
            [binding] = site["bindings"]
            target = graph.nodes[binding["target_id"]]
            result.append(target.id if target.origin == NodeOrigin.SOURCE else None)
        return result

    assert targets("Child.run") == [
        "Base:Lib.Base.read",
        "Base:Lib.Base.read",
        "Base:Lib.Base.format",
        None,
        "Child:App.Child.local",
        "Child:App.Child.local",
    ]
    assert targets("Child.stat") == [None, None, None, "Base:Lib.Base.format"]
    assert targets("outside") == [None, None]


def test_php_closures_keep_class_scope_but_static_closures_have_no_instance(tmp_path: Path) -> None:
    path = tmp_path / "Example.php"
    path.write_text("""<?php
class Base { protected function read() {} }
class Example extends Base {
    private static function helper() {}
    function run() {
        $a = fn() => parent::read();
        $b = static fn() => parent::read();
        $c = static function() { return fn() => parent::read(); };
        $d = static function() { Example::helper(); };
        function named() { Example::helper(); }
    }
    static function stat() { return fn() => parent::read(); }
}
""")
    graph = parse_file(str(path), "php", strict=True)
    calls = [
        e
        for e in graph.edges
        if e.kind == EdgeKind.CALLS and not dict(e.attributes).get("deferred")
    ]
    assert len(calls) == 6
    assert {
        e.location.start_line: e.target_id
        for e in calls
        if e.location and graph.nodes[e.target_id].origin == NodeOrigin.SOURCE
    } == {6: "Example:Base.read", 9: "Example:Example.helper"}


@pytest.mark.parametrize("class_first", [False, True])
def test_php_namespace_prefix_is_not_class_scope(tmp_path: Path, class_first: bool) -> None:
    definition = r"""namespace Lib {
    class Holder { public static function show() {} private static function hidden() {} }
}"""
    caller = r"""namespace Lib\Holder {
    use Lib\Holder as H;
    function run() { H::show(); H::hidden(); }
}
namespace Lib\Holder\Nested { function other() { \Lib\Holder::hidden(); } }"""
    path = tmp_path / "Names.php"
    path.write_text("<?php\n" + (definition + caller if class_first else caller + definition))
    graph = parse_file(str(path), "php", strict=True)
    assert graph.nodes["Names:Lib.Holder"].kind == NodeKind.CLASS
    assert graph.nodes["Names:Lib.Holder#namespace"].kind == NodeKind.NAMESPACE
    assert graph.nodes["Names:Lib.Holder.Nested"].kind == NodeKind.NAMESPACE
    assert any(
        e.source_id == "Names:Lib.Holder#namespace"
        and e.target_id == "Names:Lib.Holder.run"
        and e.kind == EdgeKind.CONTAINS
        for e in graph.edges
    )
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert len(calls) == 3
    assert [e.target_id for e in calls if graph.nodes[e.target_id].origin == NodeOrigin.SOURCE] == [
        "Names:Lib.Holder.show"
    ]


@pytest.mark.parametrize("single_file", [False, True])
def test_php_one_method_cannot_disambiguate_two_classes(tmp_path: Path, single_file: bool) -> None:
    first = "class Widget { public static function show() {} }"
    other = "class Widget {}"
    if single_file:
        first = f"if ($pick) {{ {first} }} else {{ {other} }}"
    else:
        (tmp_path / "Other.php").write_text("<?php namespace Lib; " + other)
    (tmp_path / "Widget.php").write_text("<?php namespace Lib; " + first)
    (tmp_path / "Caller.php").write_text(r"""<?php namespace Demo;
use Lib\Widget as W;
function run() {
    W::show();
    attach(W::show(...), [W::class, 'show'], 'Lib\Widget::show');
}
""")
    graph = parse_directory(str(tmp_path), "php", strict=True)
    discover_callable_references(graph)
    assert not any(e.kind == EdgeKind.REFERENCES for e in graph.edges)
    assert all(
        graph.nodes[e.target_id].origin == NodeOrigin.PROXY
        for e in graph.edges
        if e.kind == EdgeKind.CALLS
    )
    assert {fact.symbol: fact.binding for fact in graph.entrypoint_evidence.values()} == {
        "W::show(...)": "ambiguous",
        "[W::class, 'show']": "ambiguous",
        r"'Lib\Widget::show'": "ambiguous",
    }


def test_php_braced_methods_are_computed_for_calls_and_acquisitions(tmp_path: Path) -> None:
    path = tmp_path / "Demo.php"
    path.write_text("""<?php
const read = 'show';
class Demo {
    public static function read() {}
    public static function show() {}
    function run() {
        Demo::{read}(); $this->{read}();
        $a = Demo::{read}(...); $b = $this->{read}(...);
        $c = Demo::READ(...);
    }
}
""")
    graph = parse_file(str(path), "php", strict=True)
    discover_callable_references(graph)
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert len(calls) == 2
    assert all(graph.nodes[e.target_id].origin == NodeOrigin.PROXY for e in calls)
    assert {fact.symbol: fact.binding for fact in graph.entrypoint_evidence.values()} == {
        "Demo::{read}(...)": "unresolved",
        "$this->{read}(...)": "unresolved",
        "Demo::READ(...)": "resolved",
    }
    [reference] = [e for e in graph.edges if e.kind == EdgeKind.REFERENCES]
    assert reference.target_id == "Demo:Demo.read"


def test_php_conditional_polyfill_retains_only_same_body_self_calls(tmp_path: Path) -> None:
    path = tmp_path / "Adapter.php"
    path.write_text("""<?php
if ($native) {
    class Adapter { public static function alternative() {} }
    return;
}
class Adapter {
    public static function run() { self::init(); self::alternative(); }
    private static function init() {}
}
class Child extends Adapter {}
function test() { Adapter::run(); }
""")
    graph = parse_file(str(path), "php", strict=True)
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert len(calls) == 3
    assert [e.target_id for e in calls if graph.nodes[e.target_id].origin == NodeOrigin.SOURCE] == [
        "Adapter:Adapter.init"
    ]
    [base] = [e for e in graph.edges if e.kind == EdgeKind.INHERITS]
    assert base.target_id == "Adapter:Adapter"


def test_php_duplicate_function_keeps_acquisitions_and_calls_ambiguous(tmp_path: Path) -> None:
    path = tmp_path / "Helpers.php"
    path.write_text("""<?php
if ($pick) { function label() {} } else { function label() {} }
function run() { label(); $f = label(...); }
""")
    graph = parse_file(str(path), "php", strict=True)
    discover_callable_references(graph)
    [call] = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert graph.nodes[call.target_id].origin == NodeOrigin.PROXY
    assert not any(e.kind == EdgeKind.REFERENCES for e in graph.edges)
    [evidence] = graph.entrypoint_evidence.values()
    assert (evidence.symbol, evidence.binding) == ("label(...)", "ambiguous")
