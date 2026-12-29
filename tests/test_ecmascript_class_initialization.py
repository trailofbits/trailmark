"""Class definition, instance initialization and method execution have distinct owners."""

from pathlib import Path

import pytest

from trailmark.models import CodeGraph, EdgeConfidence, EdgeKind, NodeKind, SourceLocation
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _calls(graph: CodeGraph, owner: str) -> list[str]:
    assert not graph.parse_diagnostics
    return [
        site.syntax
        for site in graph.call_sites.values()
        if site.caller_id == owner and site.execution == "call"
    ]


@pytest.mark.parametrize("extension", ["js", "jsx", "cjs", "mjs", "ts", "tsx"])
def test_static_block_and_method_have_independent_callers(tmp_path: Path, extension: str) -> None:
    path = tmp_path / f"app.{extension}"
    export = "" if extension == "cjs" else "export default "
    path.write_text(
        "function mark() { return 1 }\n"
        f"{export}class Box {{\n"
        "  static { mark() } // mark()\n"
        "  run() { return mark() }\n"
        "}\n"
    )
    graph = parse_file(str(path), strict=True)
    expected = {
        "app": SourceLocation(str(path), 3, 3, 11, 17),
        "app:Box.run": SourceLocation(str(path), 4, 4, 17, 23),
    }
    calls = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert len(calls) == 2
    assert {edge.source_id: edge.location for edge in calls} == expected
    assert all(
        edge.target_id == "app:mark" and edge.confidence == EdgeConfidence.CERTAIN for edge in calls
    )
    assert len(graph.call_sites) == 2
    assert {site.caller_id: site.location for site in graph.call_sites.values()} == expected
    assert all(site.syntax == "mark()" for site in graph.call_sites.values())
    engine = QueryEngine.from_snapshot(QueryEngine.from_graph(graph).to_snapshot())
    assert {item["id"] for item in engine.callers_of("app:mark")} == set(expected)


@pytest.mark.parametrize("extension", ["js", "ts", "jsx", "tsx"])
def test_class_definition_order_and_instance_fields(tmp_path: Path, extension: str) -> None:
    path = tmp_path / f"app.{extension}"
    helpers = (
        "function hit(label) { return label; }\n"
        "function base() { return class {}; }\n"
        "function key() { return 'field'; }\n"
    )
    # TypeScript accepts computed methods but rejects a call as a field key (TS1166).
    member = "[key()]() {}\n  value" if extension.startswith("ts") else "[key()]"
    definition = """class Box extends base() {
  static #first = hit('static-field');
  MEMBER = hit('instance');
  static { hit('block'); }
  [hit('method-key')]() { hit('body'); }
  static callback = () => hit('callback');
  static = hit('named-static');
}""".replace("MEMBER", member)
    for prefix, declaration, owner in (
        ("app:", definition, "app"),
        ("app:make.", f"function make() {{ {definition} return Box; }}", "app:make"),
    ):
        path.write_text(helpers + declaration)
        graph = parse_file(str(path), strict=True)
        assert _calls(graph, owner) == [
            "base()",
            "key()",
            "hit('method-key')",
            "hit('static-field')",
            "hit('block')",
        ]
        assert _calls(graph, prefix + "Box") == ["hit('instance')", "hit('named-static')"]
        assert _calls(graph, prefix + "Box.callback") == ["hit('callback')"]
        assert _calls(graph, prefix + "Box.[hit('method-key')]") == ["hit('body')"]
        assert sum(site.execution == "call" for site in graph.call_sites.values()) == 9


@pytest.mark.parametrize("extension", ["js", "ts"])
def test_moving_a_static_call_across_a_handler_changes_the_trace(
    tmp_path: Path, extension: str
) -> None:
    path = tmp_path / f"app.{extension}"
    before = "function fail() { throw 'bad'; }\nclass Box { static { "
    for block, outcome in (("try { fail(); } catch {}", "caught"), ("fail();", "graph_boundary")):
        path.write_text(before + block + " } }")
        graph = parse_file(str(path), strict=True)
        assert _calls(graph, "app") == ["fail()"]
        (site,) = graph.call_sites.values()
        (route,) = QueryEngine.from_graph(graph).error_trace("app:fail")["paths"]
        assert route["outcome"] == outcome
        assert route["steps"][1]["node_id"] == "app"
        assert route["steps"][1]["call_site_id"] == site.id


@pytest.mark.parametrize("extension", ["js", "ts"])
def test_nested_classes_keep_their_evaluation_scope(tmp_path: Path, extension: str) -> None:
    path = tmp_path / f"app.{extension}"
    path.write_text(
        """function hit(label) { return label; }
export const Main = class {
  static nested = class Inner { static { hit('static'); } };
  member = class Inner { static { hit('member'); } };
  static callback = () => class Local { static { hit('callback'); } };
};
"""
    )
    graph = parse_file(str(path), strict=True)
    (outer,) = [
        unit.id
        for unit in graph.nodes.values()
        if unit.kind == NodeKind.CLASS and unit.location.start_line == 2
    ]
    assert _calls(graph, "app") == ["hit('static')"]
    assert _calls(graph, outer) == ["hit('member')"]
    assert _calls(graph, outer + ".callback") == ["hit('callback')"]


@pytest.mark.parametrize("language,extension", [("javascript", "js"), ("typescript", "ts")])
def test_static_imports_respect_block_bindings(
    tmp_path: Path, language: str, extension: str
) -> None:
    (tmp_path / f"helpers.{extension}").write_text("export function tick() {}")
    (tmp_path / f"app.{extension}").write_text(
        """import { tick } from './helpers';
const other = () => {};
class Box {
  static { const tick = other; tick(); }
  static { tick(); }
}"""
    )
    graph = parse_directory(str(tmp_path), language, strict=True)
    assert _calls(graph, "app") == ["tick()", "tick()"]
    first, second = (edge for edge in graph.edges if edge.kind == EdgeKind.CALLS)
    assert graph.nodes[first.target_id].kind == NodeKind.PROXY
    assert dict(first.attributes)["binding_blocked"]
    assert (second.target_id, second.confidence) == ("helpers:tick", EdgeConfidence.INFERRED)


@pytest.mark.parametrize("extension", ["jsx", "tsx"])
def test_jsx_expression_and_registered_callback_remain_separate(
    tmp_path: Path, extension: str
) -> None:
    path = tmp_path / f"app.{extension}"
    path.write_text(
        """function hit(label) { return label; }
function listen(callback) {}
class View {
  static setup = <span>{hit('static')}</span>;
  row = <span>{hit('member')}</span>;
  static { listen(() => <span>{hit('callback')}</span>); }
}
"""
    )
    graph = parse_file(str(path), strict=True)
    assert _calls(graph, "app") == ["hit('static')", "listen(() => <span>{hit('callback')}</span>)"]
    assert _calls(graph, "app:View") == ["hit('member')"]
    assert _calls(graph, "app:View.$lambda@6_18") == ["hit('callback')"]


@pytest.mark.parametrize("extension", ["js", "ts"])
def test_method_parameter_does_not_shadow_its_computed_key(tmp_path: Path, extension: str) -> None:
    path = tmp_path / f"app.{extension}"
    path.write_text(
        "function key() { return 'run'; }\nclass Box { [key()](key) { return key(); } }"
    )
    graph = parse_file(str(path), strict=True)
    assert _calls(graph, "app") == ["key()"]
    assert _calls(graph, "app:Box.[key()]") == ["key()"]
    calls = {edge.source_id: edge for edge in graph.edges if edge.kind == EdgeKind.CALLS}
    assert calls["app"].target_id == "app:key"
    assert dict(calls["app:Box.[key()]"].attributes)["binding_blocked"]


def test_computed_key_callback_keeps_the_outer_receiver(tmp_path: Path) -> None:
    # TypeScript disallows `this` in a computed property name (TS2465).
    path = tmp_path / "app.js"
    path.write_text(
        """function register(fn) { return 'run'; }
class Outer {
  key() {}
  make() {
    return class Inner {
      key() {}
      [register(() => this.key())]() { this.key(); }
    };
  }
}
"""
    )
    graph = parse_file(str(path), strict=True)
    calls = {
        edge.source_id: edge.target_id
        for edge in graph.edges
        if edge.kind == EdgeKind.CALLS and not dict(edge.attributes).get("deferred")
    }
    assert calls == {
        "app:Outer.make": "app:register",
        "app:Outer.make.$lambda@7_16": "app:Outer.key",
        "app:Outer.make.Inner.[register(() => this.key())]": "app:Outer.make.Inner.key",
    }


def test_typescript_ambient_heritage_and_local_decorators(tmp_path: Path) -> None:
    path = tmp_path / "app.ts"
    path.write_text(
        """function base() { return class {}; }
function decorate(name) { return (value, context) => {}; }
declare class Ambient extends base() {}
class Actual extends base() {}
function make() {
  @decorate('class')
  class Box {
    @decorate('field') x = 1;
    @decorate('method') run() {}
  }
  return Box;
}
"""
    )
    graph = parse_file(str(path), strict=True)
    assert _calls(graph, "app") == ["base()"]
    (base,) = [site for site in graph.call_sites.values() if site.syntax == "base()"]
    assert base.location.start_line == 4
    assert _calls(graph, "app:make") == [
        "decorate('class')",
        "decorate('field')",
        "decorate('method')",
    ]
    assert _calls(graph, "app:make.Box.run") == []


@pytest.mark.parametrize("extension", ["js", "ts"])
def test_nested_handlers_and_rejections_follow_the_execution_owner(
    tmp_path: Path, extension: str
) -> None:
    path = tmp_path / f"app.{extension}"
    path.write_text(
        """function fail() { throw 'bad'; }
class Outer {
  member = class Inner { static { try { fail(); } catch {} } };
  [(class Key { static { try { fail(); } catch {} } }).name]() {}
  pending = Promise.reject('member');
  static setup = Promise.reject('static');
  callback = () => Promise.reject('callback');
}
"""
    )
    graph = parse_file(str(path), strict=True)
    routes = QueryEngine.from_graph(graph).error_trace("app:fail")["paths"]
    assert sorted((route["steps"][-1]["node_id"], route["outcome"]) for route in routes) == [
        ("app", "caught"),
        ("app:Outer", "caught"),
    ]
    assert {
        owner: [signal.expression for signal in evidence.signals]
        for owner, evidence in graph.error_evidence.items()
        if evidence.signals
    } == {
        "app": ["Promise.reject('static')"],
        "app:Outer": ["Promise.reject('member')"],
        "app:Outer.callback": ["Promise.reject('callback')"],
    }
