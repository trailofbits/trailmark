"""Julia's explicit @main marker and its existing main name heuristic."""

from pathlib import Path
from typing import Any

import pytest

from trailmark.analysis.entrypoints import detect_entrypoints
from trailmark.models.edges import EdgeConfidence, EdgeKind
from trailmark.parse import parse_file
from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _markers(engine: QueryEngine) -> list[dict[str, Any]]:
    return [e for e in engine.entrypoint_evidence() if e["rule"] == "julia.main"]


@pytest.mark.parametrize(
    ("method", "call_line"),
    [
        ("(@main)(args::Vector{String})::Int = work(args)", 2),
        ("function (@main)(args::Vector{String})::Int\n    work(args)\nend", 3),
        ("@main(args::Vector{String})::Int = work(args)", 2),
    ],
)
def test_main_owns_its_body_without_script_calls(
    tmp_path: Path, method: str, call_line: int
) -> None:
    path = tmp_path / "app.jl"
    source = f"work(args) = 17\n{method}\n"
    path.write_text(source)
    graph = parse_file(str(path), strict=True)
    entry = graph.nodes["app:main"]
    assert entry.location.start_line == 2 and entry.location.start_col == 0
    assert entry.location.end_line == len(source.splitlines())
    [param] = entry.parameters
    assert param.name == "args"
    assert param.type_ref and param.type_ref.name == "Vector{String}"
    assert entry.return_type and entry.return_type.name == "Int"
    [call] = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert (call.source_id, call.target_id) == ("app:main", "app:work")
    assert call.confidence == EdgeConfidence.INFERRED
    assert call.location and call.location.start_line == call_line
    assert call.location.start_col == source.splitlines()[call_line - 1].index("work")
    engine = QueryEngine.from_directory(str(tmp_path), language="julia")
    [tag] = engine.attack_surface()
    assert tag["node_id"] == "app:main" and tag["kind"] == "user_input"
    assert tag["trust_level"] == "trusted_internal" and tag["asset_value"] == "low"
    [marker] = _markers(engine)
    assert marker["node_id"] == "app:main" and marker["symbol"] == "@main"
    assert marker["reported"] and marker["binding"] == "resolved"
    assert marker["unresolved"] == [
        "runtime_activation",
        "launcher_version",
        "main_binding",
        "method_dispatch",
    ]
    column = method.index("@main")
    assert marker["location"] == {
        "file_path": str(path),
        "start_line": 2,
        "end_line": 2,
        "start_col": column,
        "end_col": column + 5,
    }
    assert len(engine.entrypoint_paths_to("work")) == 1
    restored = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    assert _markers(restored) == [marker]


@pytest.mark.parametrize("spelling", ["@main", "(@main)"])
def test_standalone_marker_keeps_existing_main_heuristic(tmp_path: Path, spelling: str) -> None:
    path = tmp_path / "app.jl"
    source = "main(args) = work(args)\nwork(xs) = 17\n"
    path.write_text(source)
    before = QueryEngine.from_directory(str(tmp_path), language="auto")
    assert [e["node_id"] for e in before.attack_surface()] == ["app:main"]
    assert [e["rule"] for e in before.entrypoint_evidence("app:main")] == ["main_name"]
    path.write_text(source + spelling + "\n")
    after = QueryEngine.from_directory(str(tmp_path), language="auto")
    assert after.parse_diagnostics() == []
    assert after.attack_surface() == before.attack_surface()
    assert after.paths_between("main", "work")
    [marker] = _markers(after)
    assert marker["node_id"] == "app:main"
    assert marker["location"]["start_line"] == 3
    assert marker["location"]["start_col"] == spelling.index("@")


@pytest.mark.parametrize("source", ["(@main)(args) = 17\n", "main(args) = 17\n@main\n"])
def test_marker_location_is_evidence_not_a_semantic_change(tmp_path: Path, source: str) -> None:
    path = tmp_path / "app.jl"
    path.write_text(source)
    before = QueryEngine.from_directory(str(tmp_path), language="julia")
    path.write_text("\n\n" + source)
    after = QueryEngine.from_directory(str(tmp_path), language="julia")
    assert after.diff_against(before)["nodes"]["modified"] == []
    [old] = _markers(before)
    [new] = _markers(after)
    assert new["location"]["start_line"] == old["location"]["start_line"] + 2
    graph = parse_file(str(path), strict=True)
    for _ in range(2):
        graph.entrypoint_evidence.clear()
        graph.entrypoints.update(detect_entrypoints(graph, str(tmp_path)))
        assert _markers(QueryEngine.from_graph(graph)) == [new]


def test_module_marker_keeps_binding_and_method_ownership(tmp_path: Path) -> None:
    path = tmp_path / "app.jl"
    path.write_text("""module Tool
    work(args) = 17
    function (@main)(args)
        work(args)
    end
end
main(args) = 0
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="auto")
    assert engine.parse_diagnostics() == []
    assert {e["node_id"] for e in engine.attack_surface()} == {"app:Tool.main", "app:main"}
    [marker] = _markers(engine)
    assert marker["node_id"] == "app:Tool.main"
    assert marker["location"]["start_line"] == 3
    assert engine.paths_between("Tool.main", "Tool.work")
    assert not engine.paths_between("app:main", "Tool.work")


def test_old_explicit_call_and_opt_in_retain_failure_owner(tmp_path: Path) -> None:
    path = tmp_path / "app.jl"
    old = 'main(args) = error("bad")\nexit(main(ARGS))\n'
    path.write_text(old)
    before = QueryEngine.from_directory(str(tmp_path), language="julia")
    assert before.paths_between("app:<script>", "app:main")
    assert _markers(before) == []
    path.write_text('(@main)(args) = error("bad")\n')
    after = QueryEngine.from_directory(str(tmp_path), language="julia")
    assert not after.paths_between("app:<script>", "app:main")
    assert len(_markers(after)) == 1
    for engine in (before, after):
        assert engine.parse_diagnostics() == []
        assert engine.exception_events("app:<script>") == []
        [failure] = engine.exception_events("app:main")
        assert failure["kind"] == "raise"
        assert failure["location"]["start_line"] == 1


@pytest.mark.parametrize("reverse", [True, False])
def test_overloading_keeps_bodies_without_guessing_dispatch(tmp_path: Path, reverse: bool) -> None:
    path = tmp_path / "app.jl"
    definitions = ["(@main)(args) = work(args)", "main() = 0"]
    if reverse:
        definitions.reverse()
    path.write_text("\n".join([*definitions, "work(xs) = 17", ""]))
    graph = parse_file(str(path), strict=True)
    [call] = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert (call.source_id, call.target_id) == (
        "app:main@2_0" if reverse else "app:main@1_0",
        "app:work",
    )
    engine = QueryEngine.from_directory(str(tmp_path), language="julia")
    assert {e["node_id"] for e in engine.attack_surface()} == {"app:main@1_0", "app:main@2_0"}
    assert _markers(engine) == []


def test_local_and_quoted_definitions_do_not_opt_in(tmp_path: Path) -> None:
    path = tmp_path / "app.jl"
    path.write_text("""function outer()
    (@main)(args) = work(args)
    main(ARGS)
end
work(xs) = 3
data = :( (@main)(args) = ignored(args) )
""")
    graph = parse_file(str(path), strict=True)
    assert "app:outer.main" in graph.nodes
    assert "app:main" not in graph.nodes
    engine = QueryEngine.from_directory(str(tmp_path), language="auto")
    assert engine.paths_between("outer.main", "work")
    assert engine.attack_surface() == _markers(engine) == []


@pytest.mark.parametrize(
    "prefix",
    [
        "macro main()\n    :other\nend\n",
        "using Other: @main\n",
        "import Other: @custom as @main\n",
        "using Other\n",
        'include("launch.jl")\n',
    ],
)
def test_unproven_macro_identity_stays_opaque(tmp_path: Path, prefix: str) -> None:
    path = tmp_path / "app.jl"
    path.write_text(prefix + "(@main)(args) = work(args)\n")
    graph = parse_file(str(path))
    assert "app:main" not in graph.nodes
    assert any(d.kind == "unsupported_syntax" for d in graph.parse_diagnostics)
    with pytest.raises(ValueError, match="Incomplete source analysis"):
        parse_file(str(path), strict=True)


@pytest.mark.parametrize(
    "source",
    [
        "@main\nmain(args) = 0",
        "main(args) = 0\n@main(args)",
        "main(args) = 0\n@main extra",
        "main(args) = 0\nflag = (@main)",
        "main(args) = 0\n@other",
        "@main() = 1",
        "@main(#= comment =#) = 1",
        "(@main; other)(args) = 1",
        "(@main(args))(other) = 1",
    ],
)
def test_only_declarations_and_following_markers_are_supported(tmp_path: Path, source: str) -> None:
    path = tmp_path / "app.jl"
    path.write_text(source + "\n")
    engine = QueryEngine.from_directory(str(tmp_path), language="julia")
    assert any(d["kind"] == "unsupported_syntax" for d in engine.parse_diagnostics())
    assert _markers(engine) == []


@pytest.mark.parametrize("source", ["(@main)(args) = ???", "function (@main)(args)\n broken(\nend"])
def test_real_syntax_errors_are_still_reported(tmp_path: Path, source: str) -> None:
    path = tmp_path / "app.jl"
    path.write_text(source + "\n")
    graph = parse_file(str(path))
    assert any(d.kind == "syntax_error" for d in graph.parse_diagnostics)
    assert "app:main" not in graph.nodes
    with pytest.raises(ValueError, match="Incomplete source analysis"):
        parse_file(str(path), strict=True)
