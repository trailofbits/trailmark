"""Parser add-ons preserve the default pipeline and its source-selection contract."""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from trailmark.cli import main
from trailmark.models.diagnostics import ParseDiagnostic
from trailmark.models.edges import CodeEdge, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, NodeKind, SourceLocation
from trailmark.parse import parse_directory, parse_file, parse_roots
from trailmark.plugins import ParserConfig, ParseRequest, ParserPlugin
from trailmark.query.api import QueryEngine
from trailmark.source_policy import SourcePolicy, SourceRoot

pytestmark = pytest.mark.mutation_fast


def _graph(request: ParseRequest) -> CodeGraph:
    graph = CodeGraph()
    for source in request.files:
        location = SourceLocation(source.path, 1, 1)
        module = CodeUnit(source.module_id, source.module_id, NodeKind.MODULE, location)
        unit = CodeUnit(f"{module.id}:plugin", "plugin", NodeKind.FUNCTION, location)
        graph.nodes.update({module.id: module, unit.id: unit})
        graph.edges.append(CodeEdge(module.id, unit.id, EdgeKind.CONTAINS))
    return graph


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch) -> Mock:
    parse = Mock(side_effect=_graph)
    entry = Mock()
    entry.load.return_value = ParserPlugin(("c", "cpp", "python"), parse, api_version=1)
    monkeypatch.setattr("trailmark.plugins.entry_points", Mock(return_value=(entry,)))
    return entry


def test_builtin_never_discovers_or_loads_plugins(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    discovery = Mock(side_effect=AssertionError("plugins must stay unloaded"))
    monkeypatch.setattr("trailmark.plugins.entry_points", discovery)
    path = tmp_path / "a.py"
    path.write_text("def builtin(): pass\n")
    assert "a:builtin" in parse_file(str(path)).nodes
    assert "a:builtin" in parse_directory(str(tmp_path), parsers={"python": "builtin"}).nodes
    discovery.assert_not_called()


def test_single_file_options_and_graph_queries(backend: Mock, tmp_path: Path) -> None:
    path = tmp_path / "a.c"
    path.write_text("")
    options = {"arguments": ["-DFLAG"]}
    graph = parse_file(str(path), parsers={"c": ParserConfig("test", options)})
    request = backend.load.return_value.parse.call_args.args[0]
    assert request.single_file
    assert request.language == "c"
    assert request.files[0].path == str(path)
    assert request.files[0].module_id == "a"
    assert request.root_path == str(tmp_path)
    assert request.options == options
    assert graph.source_file_counts == {"c": 1}
    assert graph.root_path == str(path)
    assert dict(graph.nodes["a:plugin"].attributes)["parser_backend"] == "test"
    engine = QueryEngine.from_graph(graph)
    assert engine.summary()["functions"] == 1
    assert json.loads(engine.to_json())["nodes"]["a:plugin"]["name"] == "plugin"
    assert engine.exception_support()[0]["events"] == "unverified"
    restored = QueryEngine.from_snapshot(engine.to_snapshot())
    assert restored.exception_support() == engine.exception_support()


@pytest.mark.parametrize("backend_name", ["test", "python"])
def test_directory_selection_headers_and_planned_ids(
    backend: Mock, tmp_path: Path, backend_name: str
) -> None:
    for name in ("a.c", "a.cpp", "a.py", "shared.h", "excluded.cpp", "vendor/dep.cpp"):
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("def builtin(): pass\n" if name.endswith(".py") else "")
    policy = SourcePolicy((SourceRoot(str(tmp_path), "root"),), exclude=("excluded.cpp",))
    graph = parse_directory(
        str(tmp_path),
        "auto",
        source_policy=policy,
        parsers={"c": backend_name, "cpp": backend_name},
    )
    requests = [call.args[0] for call in backend.load.return_value.parse.call_args_list]
    assert {r.language for r in requests} == {"c", "cpp"}
    assert {Path(f.path).name for r in requests for f in r.files} == {"a.c", "a.cpp", "shared.h"}
    assert next(r for r in requests if r.language == "cpp").files[-1].module_id == r"shared\.h"
    assert graph.source_file_counts == {"python": 1, "c": 1, "cpp": 2}
    assert {r"a\.c:plugin", r"a\.cpp:plugin", "a:builtin"} <= graph.nodes.keys()
    assert graph.language == "polyglot"
    support = {
        row["language"]: row["events"] for row in QueryEngine.from_graph(graph).exception_support()
    }
    assert support == {"python": "partial", "c": "unverified", "cpp": "unverified"}


def test_multiple_roots_namespace_plugin_nodes(backend: Mock, tmp_path: Path) -> None:
    roots = []
    for name in ("app", "dep"):
        root = tmp_path / name
        root.mkdir()
        (root / "a.c").write_text("")
        roots.append(SourceRoot(str(root), name))
    graph = parse_roots(SourcePolicy(tuple(roots)), "c", parsers={"c": "test"})
    assert {r"app::a\.c:plugin", r"dep::a\.c:plugin"} <= graph.nodes.keys()
    assert graph.source_file_counts == {"c": 2}


def test_empty_plugin_input_still_has_explicit_coverage(backend: Mock, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="No source files inspected"):
        parse_directory(str(tmp_path), "c", parsers={"c": "test"})
    graph = parse_directory(str(tmp_path), "c", parsers={"c": "test"}, allow_empty=True)
    assert graph.nodes == {}
    assert graph.source_file_counts == {"c": 0}


def test_missing_or_duplicate_entry_points(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = tmp_path / "a.c"
    path.write_text("")
    for entries, message in (((), "not installed"), ((Mock(), Mock()), "Multiple plugins")):
        discovery = Mock(return_value=entries)
        monkeypatch.setattr("trailmark.plugins.entry_points", discovery)
        with pytest.raises(ValueError, match=message):
            parse_file(str(path), parsers={"c": "test"})
        discovery.assert_called_once_with(group="trailmark.parsers", name="test")


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (object(), "ParserPlugin object"),
        (ParserPlugin(("c",), _graph, api_version=999), "API version"),
        (ParserPlugin(("python",), _graph, api_version=1), "does not support language"),
    ],
)
def test_rejects_invalid_or_incompatible_plugins(
    backend: Mock, tmp_path: Path, value: object, message: str
) -> None:
    path = tmp_path / "a.c"
    path.write_text("")
    backend.load.return_value = value
    with pytest.raises(ValueError, match=message):
        parse_file(str(path), parsers={"c": "test"})


@pytest.mark.parametrize("phase", ["load", "parse"])
def test_failure_is_actionable_and_never_falls_back(
    backend: Mock, tmp_path: Path, phase: str
) -> None:
    path = tmp_path / "a.c"
    path.write_text("int builtin(void) { return 0; }")
    target = backend.load if phase == "load" else backend.load.return_value.parse
    target.side_effect = RuntimeError("compiler is unavailable")
    with pytest.raises(ValueError, match="Parser backend 'test': compiler is unavailable"):
        parse_file(str(path), parsers={"c": "test"})


def test_wrong_graph_or_unselected_source_is_rejected(backend: Mock, tmp_path: Path) -> None:
    path = tmp_path / "a.c"
    path.write_text("")

    def outside(request: ParseRequest) -> CodeGraph:
        graph = _graph(request)
        unit = next(iter(graph.nodes.values()))
        graph.nodes[unit.id] = replace(unit, location=SourceLocation("/outside.c", 1, 1))
        return graph

    for result, message in ((lambda _: None, "CodeGraph"), (outside, "outside selected files")):
        backend.load.return_value.parse.side_effect = result
        with pytest.raises(ValueError, match=message):
            parse_file(str(path), parsers={"c": "test"})


def test_plugin_diagnostics_respect_strict_mode(backend: Mock, tmp_path: Path) -> None:
    path = tmp_path / "a.c"
    path.write_text("")

    def diagnosed(request: ParseRequest) -> CodeGraph:
        graph = _graph(request)
        graph.parse_diagnostics.append(
            ParseDiagnostic(
                "c", "test", SourceLocation(str(path), 1, 1), "error", "missing include"
            )
        )
        return graph

    backend.load.return_value.parse.side_effect = diagnosed
    assert parse_file(str(path), parsers={"c": "test"}).parse_diagnostics
    with pytest.raises(ValueError, match="Incomplete source analysis.*missing include"):
        parse_directory(str(tmp_path), "c", parsers={"c": "test"}, strict=True)


@pytest.mark.parametrize(
    ("selection", "message"),
    [
        ({"unknown": "test"}, "selection language"),
        ({"c": " "}, "must not be empty"),
        ({"c": ParserConfig("builtin", {"x": 1})}, "does not accept plugin options"),
    ],
)
def test_invalid_selection_fails_early(selection: dict, message: str, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=message):
        parse_directory(str(tmp_path), "auto", parsers=selection, allow_empty=True)


@pytest.mark.parametrize("command", ["analyze", "entrypoints", "augment", "diagram", "diff"])
def test_cli_routes_parser_selection(
    backend: Mock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    (tmp_path / "a.c").write_text("")
    arguments = ["trailmark", command, str(tmp_path)]
    if command == "diagram":
        arguments = ["trailmark", command, "--target", str(tmp_path), "--type", "containment"]
    if command == "augment":
        arguments.append("--json")
    if command == "diff":
        arguments.append(str(tmp_path))
    arguments += ["--language", "c", "--parser", "c=test", "--parser-options", 'c={"flag": 1}']
    monkeypatch.setattr(sys, "argv", arguments)
    main()
    assert backend.load.return_value.parse.call_args.args[0].options == {"flag": 1}
    assert capsys.readouterr().out


@pytest.mark.parametrize(
    "arguments",
    [
        ["--parser", "c=test", "--parser", "c=test"],
        ["--parser-options", "c={}"],
        ["--parser", "c=test", "--parser-options", "c=[]"],
        ["--parser", "c=test", "--parser-options", "c={}", "--parser-options", "c={}"],
    ],
)
def test_cli_rejects_ambiguous_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arguments: list[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["trailmark", "analyze", str(tmp_path), *arguments])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2


def test_query_engine_accepts_plugin_selection(backend: Mock, tmp_path: Path) -> None:
    (tmp_path / "a.c").write_text("")
    engine = QueryEngine.from_directory(str(tmp_path), "c", parsers={"c": "test"})
    assert json.loads(engine.to_json())["nodes"][r"a\.c:plugin"]["name"] == "plugin"
