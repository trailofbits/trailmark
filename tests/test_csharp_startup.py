"""C# startup selection and ownership of top-level execution."""

from pathlib import Path

import pytest

from trailmark.analysis.entrypoints import detect_entrypoints
from trailmark.models import EdgeConfidence, EdgeKind, NodeOrigin, SourceLocation
from trailmark.parse import parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast

_STARTUP = "Program:<top-level>"
_OTHER = "class Other { public static void Main() { Helper(); } static void Helper() {} }\n"
_BODY = "Start();\nvoid Start() { }\n"


def test_top_level_body_owns_only_its_statements(tmp_path: Path) -> None:
    path = tmp_path / "Program.cs"
    path.write_text("using System;\n" + _BODY + _OTHER)
    graph = parse_file(str(path), strict=True)
    assert set(detect_entrypoints(graph, str(tmp_path))) == {_STARTUP}
    body = graph.nodes[_STARTUP]
    assert body.origin == NodeOrigin.SOURCE
    assert body.location == SourceLocation(str(path), 2, 3, 0, 16)
    assert [
        (e.source_id, e.target_id, e.confidence, e.location)
        for e in graph.edges
        if e.kind == EdgeKind.CALLS and e.source_id == _STARTUP
    ] == [
        (_STARTUP, "Program:Start", EdgeConfidence.CERTAIN, SourceLocation(str(path), 2, 2, 0, 7))
    ]
    assert [
        (e.source_id, e.target_id)
        for e in graph.edges
        if e.kind == EdgeKind.CALLS and e.source_id != _STARTUP
    ] == [("Program:Other.Main", "Program:Other.Helper")]
    assert [
        (s.caller_id, s.location.start_line)
        for s in graph.call_sites.values()
        if s.caller_id == _STARTUP
    ] == [(_STARTUP, 2)]


def test_moving_main_between_files_preserves_startup(tmp_path: Path) -> None:
    program = tmp_path / "Program.cs"
    program.write_text(_BODY + _OTHER)
    combined = QueryEngine.from_directory(str(tmp_path), "c_sharp", strict=True)
    program.write_text(_BODY)
    (tmp_path / "Other.cs").write_text(_OTHER)
    split = QueryEngine.from_directory(str(tmp_path), "auto", strict=True)
    for engine, module in [(combined, "Program"), (split, "Other")]:
        assert [(e["node_id"], e["kind"], e["trust_level"]) for e in engine.attack_surface()] == [
            (_STARTUP, "user_input", "trusted_internal")
        ]
        assert [c["id"] for c in engine.callers_of("Program:Start")] == [_STARTUP]
        assert [c["id"] for c in engine.callers_of(f"{module}:Other.Helper")] == [
            f"{module}:Other.Main"
        ]
        assert engine.entrypoint_evidence(f"{module}:Other.Main") == []
        (evidence,) = engine.entrypoint_evidence(_STARTUP)
        assert evidence["rule"] == "csharp.top_level"
        assert evidence["location"]["file_path"] == str(program)
        assert evidence["unresolved"] == ["runtime_activation", "project_membership"]
        (site,) = engine.call_sites(_STARTUP)
        assert site["bindings"] == [{"target_id": "Program:Start", "confidence": "certain"}]
    assert not any(split.diff_against(combined)["entrypoints"].values())
    program.write_text("using System;\n")
    explicit = QueryEngine.from_directory(str(tmp_path), "c_sharp", strict=True)
    changes = explicit.diff_against(split)["entrypoints"]
    assert [e["id"] for e in changes["removed"]] == [_STARTUP]
    assert [e["id"] for e in changes["added"]] == ["Other:Other.Main"]


@pytest.mark.parametrize("project", ["App.csproj", "APP.CSPROJ"])
def test_top_level_precedence_stops_at_project_boundaries(tmp_path: Path, project: str) -> None:
    for folder in ("Web/Legacy", "Web/Tool", "Standalone"):
        (tmp_path / folder).mkdir(parents=True)
        (tmp_path / folder / "Other.cs").write_text(_OTHER)
    for folder in ("Web", "Web/Tool"):
        (tmp_path / folder / project).write_text('<Project Sdk="Microsoft.NET.Sdk" />')
    (tmp_path / "Web/Program.cs").write_text(_BODY)
    engine = QueryEngine.from_directory(str(tmp_path), "auto", strict=True)
    assert {e["node_id"] for e in engine.attack_surface()} == {
        "Web.Program:<top-level>",
        "Web.Tool.Other:Other.Main",
        "Standalone.Other:Other.Main",
    }


def test_ambiguous_project_membership_only_suppresses_same_file_main(tmp_path: Path) -> None:
    for project in ("First", "Second"):
        (tmp_path / f"{project}.csproj").write_text('<Project Sdk="Microsoft.NET.Sdk" />')
    (tmp_path / "Program.cs").write_text(_BODY + _OTHER)
    (tmp_path / "Tool.cs").write_text("class Tool { static void Main() {} }")
    engine = QueryEngine.from_directory(str(tmp_path), "c_sharp", strict=True)
    assert {e["node_id"] for e in engine.attack_surface()} == {_STARTUP, "Tool:Tool.Main"}


def test_top_level_and_local_exception_owners(tmp_path: Path) -> None:
    program = tmp_path / "Program.cs"
    local = "void Start() { throw new System.Exception(); }\n"
    program.write_text(local)
    graph = parse_file(str(program), strict=True)
    assert graph.nodes[_STARTUP].exception_events == ()
    assert len(graph.nodes["Program:Start"].exception_events) == 1
    program.write_text(local + "Start();\n")
    direct = QueryEngine.from_directory(str(tmp_path), "c_sharp", strict=True)
    program.write_text(local + "try { Start(); } catch { }\n")
    caught = QueryEngine.from_directory(str(tmp_path), "c_sharp", strict=True)
    for engine, outcome in [(direct, "graph_boundary"), (caught, "caught")]:
        (path,) = engine.error_trace("Program:Start")["paths"]
        assert path["outcome"] == outcome
        assert path["steps"][1]["node_id"] == _STARTUP
        assert [e["id"] for e in engine.callees_of(_STARTUP)] == ["Program:Start"]
