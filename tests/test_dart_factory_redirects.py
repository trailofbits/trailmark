"""Source ownership and constructor lookup for Dart factory redirects."""

from dataclasses import replace
from pathlib import Path

import pytest
from tree_sitter import Parser
from tree_sitter_language_pack import get_language

from trailmark.models import CodeGraph, EdgeConfidence, EdgeKind, NodeKind, SourceLocation
from trailmark.parse import parse_directory, parse_file
from trailmark.parsers._call_sites import collect_call_sites
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _parse(tmp_path: Path, text: str) -> CodeGraph:
    path = tmp_path / "app.dart"
    path.write_text(text)
    graph = parse_file(str(path), strict=True)
    assert not graph.parse_diagnostics
    return graph


def _calls(graph: CodeGraph) -> dict[str, str]:
    edges = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert len({edge.source_id for edge in edges}) == len(edges) == len(graph.call_sites)
    assert all(edge.confidence == EdgeConfidence.INFERRED for edge in edges)
    return {edge.source_id: edge.target_id for edge in edges}


def test_factory_redirect_has_its_own_declaration_and_call_site(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path,
        """abstract class Box {
  factory Box(int value) = Impl.named;
}
class Impl implements Box {
  Impl.named(int x);
}
void named() {}
Box build() => Box(7);
""",
    )
    owner = "app:Box.Box"
    target = "app:Impl.Impl.named"
    assert _calls(graph) == {"app:build": owner, owner: target}
    path = str(tmp_path / "app.dart")
    unit = graph.nodes[owner]
    assert unit.name == "Box" and unit.kind == NodeKind.METHOD
    assert dict(unit.attributes)["dart_constructor"] and unit.return_type is None
    assert unit.location == SourceLocation(path, 2, 2, 2, 37)
    (parameter,) = unit.parameters
    assert parameter.name == "value"
    assert parameter.type_ref is not None and parameter.type_ref.name == "int"
    (edge,) = [edge for edge in graph.edges if edge.source_id == owner]
    assert edge.location == SourceLocation(path, 2, 2, 25, 37)
    (site,) = [site for site in graph.call_sites.values() if site.caller_id == owner]
    assert site.location == edge.location and site.syntax == "= Impl.named"
    assert site.execution == "call" and site.receiver is None and not site.arguments
    assert site.gaps == ("argument_syntax_unavailable",)
    engine = QueryEngine.from_snapshot(QueryEngine.from_graph(graph).to_snapshot())
    assert [item["id"] for item in engine.callers_of(target)] == [owner]
    assert engine.callers_of("app:named") == []
    (saved,) = engine.call_sites(owner)
    assert saved["syntax"] == site.syntax
    assert saved["bindings"] == [{"target_id": target, "confidence": "inferred"}]


@pytest.mark.parametrize("concise", [False, True])
def test_generic_const_factory_keeps_parameters_and_target_syntax(
    tmp_path: Path, concise: bool
) -> None:
    factory, target = ("make", "new named") if concise else ("Box.make", "Impl.named")
    graph = _parse(
        tmp_path,
        f"""abstract class Box<T> {{
  const factory {factory}(T value, {{required bool flag, int? count}})
      = /* Impl.wrong */ Impl<T>
        .named;
}}
class Impl<T> implements Box<T> {{
  const {target}(T value, {{required bool flag, int? count}});
}}
""",
    )
    owner = "app:Box.Box.make"
    assert _calls(graph) == {owner: "app:Impl.Impl.named"}
    unit = graph.nodes[owner]
    assert unit.name == "Box.make" and unit.return_type is None
    assert [p.name for p in unit.parameters] == ["value", "flag", "count"]
    assert [p.type_ref.name for p in unit.parameters if p.type_ref] == ["T", "bool", "int"]
    assert unit.location.start_line == 2 and unit.location.end_line == 4
    (site,) = graph.call_sites.values()
    assert site.location == SourceLocation(str(tmp_path / "app.dart"), 3, 4, 6, 14)
    assert site.syntax == "= /* Impl.wrong */ Impl<T>\n        .named"
    assert site.execution == "call" and site.arguments == ()


@pytest.mark.parametrize(
    ("factory", "target", "constructor"),
    [("Box", "Impl", "Impl"), ("", "Impl.new", "new"), ("Box.new", "Impl", "Impl.new")],
)
def test_factory_chains_preserve_each_hop_and_declaration_order(
    tmp_path: Path, factory: str, target: str, constructor: str
) -> None:
    outer = f"abstract class Box {{ factory {factory}([int? size]) = Middle.wrap; }}"
    middle = (
        f"abstract class Middle implements Box {{ factory Middle.wrap([int? size]) = {target}; }}"
    )
    concrete = f"class Impl implements Middle {{ {constructor}([int? size]); }}"
    for classes in ((outer, middle, concrete), (concrete, outer, middle)):
        graph = _parse(tmp_path, "\n".join(classes))
        assert _calls(graph) == {
            "app:Box.Box": "app:Middle.Middle.wrap",
            "app:Middle.Middle.wrap": "app:Impl.Impl",
        }
        assert [p.name for p in graph.nodes["app:Box.Box"].parameters] == ["size"]
        assert graph.nodes["app:Box.Box"].return_type is None
        assert {s.syntax for s in graph.call_sites.values()} == {"= Middle.wrap", f"= {target}"}


def test_factory_to_factory_and_generative_redirects_differ(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path,
        """class Box {
  factory Box() = Box.create;
  factory Box.create() => Box._();
  Box._() : this.named();
  Box.named();
}
""",
    )
    assert _calls(graph) == {
        "app:Box.Box": "app:Box.Box.create",
        "app:Box.Box.create": "app:Box.Box._",
        "app:Box.Box._": "app:Box.Box.named",
    }
    assert {s.syntax for s in graph.call_sites.values()} == {
        "= Box.create",
        "Box._()",
        ": this.named()",
    }


def test_invalid_cycle_retains_each_explicit_source_hop_once(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path,
        "class Box { factory Box() = Box.again; factory Box.again() = Box; }",
    )
    assert _calls(graph) == {
        "app:Box.Box": "app:Box.Box.again",
        "app:Box.Box.again": "app:Box.Box",
    }


def test_redirect_forwards_failure_to_the_callers_handler(tmp_path: Path) -> None:
    prelude = """abstract class Box { factory Box() = Impl.named; }
class Impl implements Box { Impl.named() { throw StateError('bad'); } }
"""
    for body, outcome in (("try { Box(); } catch (_) {}", "caught"), ("Box();", "graph_boundary")):
        graph = _parse(tmp_path, prelude + f"void main() {{ {body} }}")
        (path,) = QueryEngine.from_graph(graph).error_trace("app:Impl.Impl.named")["paths"]
        assert path["outcome"] == outcome
        assert [step["node_id"] for step in path["steps"][:3]] == [
            "app:Impl.Impl.named",
            "app:Box.Box",
            "app:main",
        ]
        site = graph.call_sites[path["steps"][1]["call_site_id"]]
        assert site.caller_id == "app:Box.Box" and site.syntax == "= Impl.named"


def _assert_unresolved(graph: CodeGraph, spelling: str) -> None:
    (site,) = graph.call_sites.values()
    assert site.caller_id == "app:Box.Box" and site.execution == "call"
    assert site.syntax == f"= {spelling}" and site.gaps == ("argument_syntax_unavailable",)
    (edge,) = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert graph.nodes[edge.target_id].kind == NodeKind.PROXY
    assert edge.confidence == EdgeConfidence.UNCERTAIN and edge.location == site.location
    assert dict(edge.attributes)["binding_blocked"]
    assert dict(edge.attributes)["raw_target"] == spelling


@pytest.mark.parametrize(
    ("parameters", "target", "extra"),
    [
        ("", "void named() {}", ""),
        ("", "named() {}", ""),
        ("", "Impl.named(); Impl.named();", ""),
        ("", "Impl.named();", "class Impl {}"),
        ("<Impl>", "Impl.named();", ""),
    ],
)
def test_factory_needs_unique_constructor_in_target_class(
    tmp_path: Path, parameters: str, target: str, extra: str
) -> None:
    graph = _parse(
        tmp_path,
        f"""abstract class Box{parameters} {{ factory Box() = Impl.named; }}
class Impl implements Box {{ {target} }}
class Other {{ Other.named(); }}
void named() {{}}
{extra}
""",
    )
    _assert_unresolved(graph, "Impl.named")


def test_bare_target_cannot_bind_a_function_or_implicit_constructor(tmp_path: Path) -> None:
    source = "abstract class Box { factory Box() = Impl; }"
    for declaration in ("void Impl() {}", "class Impl implements Box {}"):
        graph = _parse(tmp_path, source + "\n" + declaration)
        _assert_unresolved(graph, "Impl")


def test_generative_redirect_cannot_target_a_redirecting_factory(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path,
        "class Box { Box() : this.named(); factory Box.named() = Box._; Box._(); }",
    )
    engine = QueryEngine.from_graph(graph)
    (generative,) = engine.call_sites("app:Box.Box")
    (factory,) = engine.call_sites("app:Box.Box.named")
    assert generative["syntax"] == ": this.named()"
    assert generative["bindings"][0]["target_id"].startswith("proxy.")
    assert factory["bindings"] == [{"target_id": "app:Box.Box._", "confidence": "inferred"}]


@pytest.mark.parametrize("alias", ["", " as lib"])
def test_moving_a_constructor_out_of_file_keeps_only_the_spelling(
    tmp_path: Path, alias: str
) -> None:
    declaration = "class Impl implements Box { Impl.named(); }"
    source = "abstract class Box { factory Box() = Impl.named; }"
    graph = _parse(tmp_path, source + "\n" + declaration)
    assert _calls(graph) == {"app:Box.Box": "app:Impl.Impl.named"}
    target = "lib.Impl.named" if alias else "Impl.named"
    (tmp_path / "app.dart").write_text(
        f"import 'impl.dart'{alias};\n" + source.replace("Impl.named", target)
    )
    (tmp_path / "impl.dart").write_text("import 'app.dart';\n" + declaration)
    (tmp_path / "other.dart").write_text("void named() {}")
    graph = parse_directory(str(tmp_path), "dart", strict=True)
    assert not graph.parse_diagnostics
    assert "impl:Impl.Impl.named" in graph.nodes
    _assert_unresolved(graph, target)


@pytest.mark.parametrize("missing", ["assignment", "suffix", "different_node"])
def test_incomplete_spans_cannot_borrow_redirect_syntax(tmp_path: Path, missing: str) -> None:
    text = "class Box { factory Box() = Box.named; Box.named(); }"
    graph = _parse(tmp_path, text)
    (edge,) = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    span = edge.location
    assert span and span.start_col and span.end_col
    location = {
        "assignment": replace(span, start_col=span.start_col + 1),
        "suffix": replace(span, end_col=span.end_col - 1),
        "different_node": replace(span, start_col=text.rindex("named"), end_col=text.rindex(";")),
    }[missing]
    graph.call_sites.clear()
    graph.edges = [replace(edge, location=location)]
    root = Parser(get_language("dart")).parse(text.encode()).root_node
    collect_call_sites(root, str(tmp_path / "app.dart"), graph)
    (site,) = graph.call_sites.values()
    assert site.execution == "unknown" and site.syntax == ""
    assert site.gaps == ("call_syntax_unavailable",)


@pytest.mark.parametrize("keyword", ["const ", "new ", ""])
def test_explicit_callers_reach_factory_and_named_constructor_once(
    tmp_path: Path, keyword: str
) -> None:
    graph = _parse(
        tmp_path,
        f"""abstract class Box<T> {{
  const factory Box.make(T value) = Impl<T>.named;
}}
class Impl<T> implements Box<T> {{
  const Impl.named(T value);
}}
void named() {{}}
void run() {{
  {keyword}Box<int>.make(1);
  {keyword}Impl<int>.named(2);
}}
""",
    )
    calls = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert len(calls) == len(graph.call_sites) == 3
    assert all(edge.confidence == EdgeConfidence.INFERRED for edge in calls)
    assert {(edge.source_id, edge.target_id) for edge in calls} == {
        ("app:run", "app:Box.Box.make"),
        ("app:Box.Box.make", "app:Impl.Impl.named"),
        ("app:run", "app:Impl.Impl.named"),
    }
    assert {
        site.syntax: [arg.expression for arg in site.arguments]
        for site in graph.call_sites.values()
        if site.caller_id == "app:run"
    } == {f"{keyword}Box<int>.make(1)": ["1"], f"{keyword}Impl<int>.named(2)": ["2"]}


def test_explicit_unnamed_constructions_with_nested_calls_and_tear_off(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path,
        """abstract class Box { const factory Box(int value) = Impl; }
class Impl implements Box { const Impl(int value); }
int value() => 4;
void run() {
  const Box(1);
  new Box(value());
  Box.new(3);
  final create = Box.new;
}
""",
    )
    sites = QueryEngine.from_graph(graph).call_sites("app:run")
    assert len(sites) == 4
    assert {site["syntax"]: site["bindings"][0]["target_id"] for site in sites} == {
        "const Box(1)": "app:Box.Box",
        "new Box(value())": "app:Box.Box",
        "Box.new(3)": "app:Box.Box",
        "value()": "app:value",
    }
    nested = next(site for site in sites if site["syntax"] == "new Box(value())")
    assert nested["arguments"][0]["expression"] == "value()"


@pytest.mark.parametrize(
    "body",
    [
        "void run(dynamic Box) { new Box(); const Box.named(); Box.new(); }",
        "void run() { final Box = 0; new Box(); new Box.named(); }",
        "class Other<Box> { void run() { new Box(); new Box.named(); } }",
    ],
)
def test_explicit_constructors_respect_name_shadowing(tmp_path: Path, body: str) -> None:
    graph = _parse(tmp_path, "class Box { const Box(); const Box.named(); }\n" + body)
    calls = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert len(calls) == len(graph.call_sites) == (3 if "dynamic" in body else 2)
    assert all(graph.nodes[edge.target_id].kind == NodeKind.PROXY for edge in calls)
    assert all(dict(edge.attributes)["binding_blocked"] for edge in calls)
    assert all(edge.confidence == EdgeConfidence.UNCERTAIN for edge in calls)


def test_explicit_construction_cannot_fall_back_to_free_function(tmp_path: Path) -> None:
    graph = _parse(tmp_path, "void Missing() {}\nvoid run() { new Missing(); }")
    (site,) = graph.call_sites.values()
    assert site.syntax == "new Missing()" and site.execution == "call"
    (edge,) = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert graph.nodes[edge.target_id].kind == NodeKind.PROXY
    assert dict(edge.attributes)["binding_blocked"]
