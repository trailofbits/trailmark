"""Module loading and DSL imports have different effects on Perl callback references."""

import json
from pathlib import Path

import pytest

from trailmark.analysis.entrypoints import detect_entrypoints
from trailmark.models.edges import EdgeKind
from trailmark.parse import parse_directory
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast

_PACKAGE = "package App::Pages;\nsub show { return 'ok' }\n1;\n"
_REFERENCE = r"\&App::Pages::show"
_ROUTE = f"get '/ok' => {_REFERENCE}"
_NAMESPACE = "App.Pages:App.Pages"
_TARGET = f"{_NAMESPACE}.show"


def _provider(root: Path, contents: str = _PACKAGE) -> None:
    folder = root / "App"
    folder.mkdir(parents=True)
    (folder / "Pages.pm").write_text(contents)


def _engine(root: Path, source: str) -> QueryEngine:
    (root / "app.pl").write_text(source)
    graph = parse_directory(str(root), language="perl")
    graph.subgraphs["review"] = set(graph.nodes)
    before = list(graph.edges)
    graph.entrypoints.update(detect_entrypoints(graph, str(root)))
    assert graph.edges == before
    assert not any(e.kind == EdgeKind.CALLS and e.target_id == _TARGET for e in before)
    engine = QueryEngine.from_graph(graph)
    assert engine.parse_diagnostics() == []
    return engine


def _span(root: Path, text: str, line: int, col: int = 0) -> dict[str, object]:
    return {
        "file_path": str(root / "app.pl"),
        "start_line": line,
        "end_line": line,
        "start_col": col,
        "end_col": col + len(text),
    }


@pytest.mark.parametrize("framework", ["Dancer", "Dancer2", "Mojolicious::Lite"])
@pytest.mark.parametrize(
    ("loader", "after"),
    [
        ("use App::Pages;", False),
        ("use App::Pages ();", False),
        ("use App::Pages;", True),
        ("use App::Pages ();", True),
        ("require App::Pages;", False),
    ],
)
def test_qualified_route_uses_a_loaded_package_without_importing_names(
    tmp_path: Path, framework: str, loader: str, after: bool
) -> None:
    _provider(tmp_path)
    lines = [loader, _ROUTE + ";"]
    if after:
        lines.reverse()
    engine = _engine(tmp_path, f"use {framework};\n" + "\n".join(lines) + "\n")
    route_line, import_line = (2, 3) if after else (3, 2)
    ref_site = _span(tmp_path, _REFERENCE, route_line, _ROUTE.index(_REFERENCE))
    snapshot = engine.to_snapshot()
    edges = [
        row
        for row in json.loads(snapshot)["graph"]["edges"]
        if row["kind"] == "imports" and row["target_id"] == _NAMESPACE
    ]
    assert len(edges) == 1
    edge = edges[0]
    assert edge["confidence"] == "inferred"
    assert edge["source_id"] == "app"
    assert edge["location"] == _span(
        tmp_path, loader.removesuffix(";") if loader.startswith("require") else loader, import_line
    )
    for query in (engine, QueryEngine.from_snapshot(snapshot, verify_sources=True)):
        assert query.subgraph_edges("review", edge_kinds=("references",)) == [
            {
                "source": "app:<script>",
                "target": _TARGET,
                "kind": "references",
                "confidence": "inferred",
                "location": ref_site,
            }
        ]
        assert query.callers_of(_TARGET) == []
        assert {
            "source": "app",
            "target": _NAMESPACE,
            "kind": "imports",
            "confidence": "inferred",
        } in query.subgraph_edges("review", edge_kinds=("imports",))
        assert [row["node_id"] for row in query.attack_surface()] == [_TARGET]
        facts = [f for f in query.entrypoint_evidence() if f["rule"] == "script.handler"]
        assert len(facts) == 1
        fact = facts[0]
        assert fact["node_id"] == _TARGET
        assert fact["binding"] == "resolved" and fact["reported"]
        assert fact["details"] == {"framework": framework}
        assert fact["unresolved"] == ["runtime_activation"]
        assert fact["location"] == _span(tmp_path, _ROUTE, route_line)


@pytest.mark.parametrize(
    "source",
    [
        f"use Dancer2;\n{_ROUTE};\n",
        f"use Dancer2;\nrequire App::Pages if $flag;\n{_ROUTE};\n",
        f"use Dancer2;\nrequire 'App/Pages.pm';\n{_ROUTE};\n",
        f"use Dancer2;\nrequire $module;\n{_ROUTE};\n",
        f"use Dancer2;\nsub loader {{ require App::Pages; }}\n{_ROUTE};\n",
        f"use Dancer2;\nno App::Pages;\n{_ROUTE};\n",
    ],
)
def test_no_inference_from_missing_or_conditional_loads(tmp_path: Path, source: str) -> None:
    _provider(tmp_path)
    engine = _engine(tmp_path, source)
    assert engine.attack_surface() == []
    assert engine.subgraph_edges("review", edge_kinds=("references",)) == []
    assert not any(
        e["confidence"] == "inferred"
        for e in engine.subgraph_edges("review", edge_kinds=("imports",))
    )


@pytest.mark.parametrize(
    "problem",
    [
        "wrong_path",
        "duplicate_package",
        "different_symbols",
        "missing_body",
        "duplicate_body",
        "replacement",
        "provider_glob",
        "caller_glob",
        "provider_eval",
        "lexical",
        "nested",
    ],
)
def test_unstable_or_ambiguous_qualified_handlers_do_not_resolve(
    tmp_path: Path, problem: str
) -> None:
    contents = {
        "missing_body": "package App::Pages; sub show; 1;",
        "duplicate_body": _PACKAGE + "sub show { 2 }\n",
        "provider_glob": _PACKAGE + "*show = $factory;\n",
        "provider_eval": _PACKAGE + "eval $src;\n",
        "lexical": "package App::Pages; my sub show { 1 } 1;",
        "nested": "package App::Pages; sub factory { sub show { 1 } } 1;",
    }.get(problem, _PACKAGE)
    if problem == "wrong_path":
        (tmp_path / "Pages.pm").write_text(contents)
    else:
        _provider(tmp_path, contents)
    if problem == "duplicate_package":
        _provider(tmp_path / "other")
    if problem == "different_symbols":
        # A unique function name cannot disambiguate which module Perl loaded.
        _provider(tmp_path / "other", "package App::Pages; sub other {} 1;")
    if problem == "replacement":
        (tmp_path / "replace.pm").write_text("sub App::Pages::show { 2 } 1;")
    change = "*App::Pages::show = $factory;\n" if problem == "caller_glob" else ""
    engine = _engine(tmp_path, f"use Dancer;\nuse App::Pages ();\n{change}{_ROUTE};\n")
    assert engine.attack_surface() == []
    assert engine.subgraph_edges("review", edge_kinds=("references",)) == []


@pytest.mark.parametrize(
    "dsl", ["use Dancer2 ();", "require Dancer2;", "use Dancer2;\npackage Other;"]
)
def test_loading_does_not_import_dsl_verbs(tmp_path: Path, dsl: str) -> None:
    _provider(tmp_path)
    engine = _engine(tmp_path, f"{dsl}\nuse App::Pages ();\n{_ROUTE};\n")
    assert engine.attack_surface() == []
    refs = engine.subgraph_edges("review", edge_kinds=("references",))
    assert [row["target"] for row in refs] == [_TARGET]


def test_module_references_bind_each_site_only_after_require(tmp_path: Path) -> None:
    _provider(tmp_path, _PACKAGE + "sub other { return 'other' }\n")
    before = f"get '/before' => {_REFERENCE};"
    other = r"\&App::Pages::other"
    statement = f"my $unused = {other}; {_ROUTE};"
    engine = _engine(tmp_path, f"use Dancer;\n{before}\nrequire App::Pages;\n{statement}\n")
    edges = engine.subgraph_edges("review", edge_kinds=("references",))
    assert {edge["target"]: edge["location"] for edge in edges} == {
        _TARGET: _span(tmp_path, _REFERENCE, 4, statement.index(_REFERENCE)),
        _NAMESPACE + ".other": _span(tmp_path, other, 4, statement.index(other)),
    }
    assert [row["node_id"] for row in engine.attack_surface()] == [_TARGET]
    sites = [f for f in engine.entrypoint_evidence() if f["rule"] == "script.handler"]
    assert [f["location"] for f in sites] == [_span(tmp_path, _ROUTE, 4, statement.index(_ROUTE))]


def test_reference_without_framework_is_not_a_call_or_route(tmp_path: Path) -> None:
    _provider(tmp_path)
    engine = _engine(tmp_path, f"my $callback = {_REFERENCE};\nuse App::Pages ();\n")
    assert engine.attack_surface() == []
    assert engine.callers_of(_TARGET) == []
    refs = engine.subgraph_edges("review", edge_kinds=("references",))
    assert [r["target"] for r in refs] == [_TARGET]


def test_late_require_identifies_package_but_not_earlier_callback(tmp_path: Path) -> None:
    _provider(tmp_path)
    engine = _engine(tmp_path, f"use Dancer2;\n{_ROUTE};\nrequire App::Pages;\n")
    assert engine.attack_surface() == []
    assert engine.subgraph_edges("review", edge_kinds=("references",)) == []
    imports = engine.subgraph_edges("review", edge_kinds=("imports",))
    assert [edge["target"] for edge in imports if edge["confidence"] == "inferred"] == [_NAMESPACE]


@pytest.mark.parametrize(
    "statement",
    [
        r"my $cb = \&show;",
        r"my $cb = \&{$name};",
        r"my $cb = \&App::Pages::absent;",
        r"sub make { return \&App::Pages::show; }",
        r"BEGIN { my $cb = \&App::Pages::show; }",
        r"if ($flag) { my $cb = \&App::Pages::show; }",
    ],
)
def test_only_literal_qualified_script_references_are_in_scope(
    tmp_path: Path, statement: str
) -> None:
    _provider(tmp_path)
    engine = _engine(tmp_path, f"use App::Pages ();\n{statement}\n")
    assert engine.subgraph_edges("review", edge_kinds=("references",)) == []
    assert engine.attack_surface() == []
