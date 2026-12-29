"""PowerShell class bases are available at parse time, independently of command lookup."""

from pathlib import Path

import pytest

from trailmark.models import CodeGraph, EdgeConfidence, EdgeKind, NodeKind, SourceLocation
from trailmark.parse import parse_directory, parse_file
from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _bases(graph: CodeGraph) -> list[tuple[str, str, SourceLocation]]:
    result = []
    for edge in graph.edges:
        if edge.kind not in {EdgeKind.INHERITS, EdgeKind.IMPLEMENTS}:
            continue
        assert edge.kind == EdgeKind.INHERITS
        assert edge.confidence == EdgeConfidence.INFERRED
        assert edge.location is not None
        assert graph.nodes[edge.target_id].kind == NodeKind.CLASS
        result.append((edge.source_id, edge.target_id, edge.location))
    return result


def test_retarget_one_parent_preserves_sibling_and_exact_spelling_span(tmp_path: Path) -> None:
    path = tmp_path / "app.ps1"
    engines = []
    for target in ("Alpha", "Bravo"):
        path.write_text(
            "class Alpha {}\nclass Bravo {}\n"
            f"class Route : <# π #> {target.swapcase()}, IDisposable {{ [void] Dispose() {{}} }}\n"
            "class Steady : Alpha {}\n"
        )
        expected = [
            ("app:Route", f"app:{target}", SourceLocation(str(path), 3, 3, 23, 28)),
            ("app:Steady", "app:Alpha", SourceLocation(str(path), 4, 4, 15, 20)),
        ]
        assert _bases(parse_file(str(path), strict=True)) == expected
        graph = parse_directory(str(tmp_path), language="powershell", strict=True)
        assert _bases(graph) == expected
        assert "app:Route.Dispose" in graph.nodes
        assert not any(e.kind == EdgeKind.CALLS for e in graph.edges)
        engines.append(QueryEngine.from_snapshot(QueryEngine.from_graph(graph).to_snapshot()))
    before, after = engines
    for old, new, previous, current in (
        (before, after, "Alpha", "Bravo"),
        (after, before, "Bravo", "Alpha"),
    ):
        diff = new.diff_against(old)["edges"]
        for key, name in (("removed", previous), ("added", current)):
            assert [(e["source"], e["kind"], e["target"]) for e in diff[key]] == [
                ("app:Route", "inherits", f"app:{name}")
            ]


def test_class_namespace_is_independent_of_functions_and_interface_spelling(tmp_path: Path) -> None:
    path = tmp_path / "app.ps1"
    path.write_text(
        "function IDisposable {}\n"
        "class IDisposable {}\n"
        "class Route\n  : idisposable,\n    IComparable\n"
        "{ [int] CompareTo([object]$x){ return 0 } }\n"
    )
    graph = parse_file(str(path), strict=True)
    assert graph.nodes["app:IDisposable"].kind == NodeKind.FUNCTION
    assert _bases(graph) == [
        ("app:Route", "app:IDisposable@24", SourceLocation(str(path), 4, 4, 4, 15))
    ]


@pytest.mark.parametrize("suffix", ["ps1", "psm1"])
def test_a_class_must_already_exist_even_on_the_same_line(tmp_path: Path, suffix: str) -> None:
    path = tmp_path / f"app.{suffix}"
    path.write_text("class Route : Base {}; class Base {}\n")
    assert _bases(parse_file(str(path), strict=True)) == []
    path.write_text("class Base {}; class Route : Base {}\n")
    assert _bases(parse_file(str(path), strict=True)) == [
        ("app:Route", "app:Base", SourceLocation(str(path), 1, 1, 29, 33))
    ]


@pytest.mark.parametrize("literal", ["./lib.psm1", "'./lib.psm1'", '"./lib.psm1"', r".\lib.psm1"])
def test_move_parent_to_a_used_module_not_an_unrelated_script(tmp_path: Path, literal: str) -> None:
    path = tmp_path / "app.ps1"
    (tmp_path / "lib.psm1").write_text("class Base {}\n")
    (tmp_path / "unrelated.ps1").write_text("class Base {}\n")
    path.write_text(f"using module {literal}\nclass Route : bAse {{}}\n")
    assert _bases(parse_file(str(path))) == []
    graph = parse_directory(str(tmp_path), language="powershell", strict=True)
    assert _bases(graph) == [("app:Route", "lib:Base", SourceLocation(str(path), 2, 2, 14, 18))]
    path.write_text(f"Import-Module {literal}\nclass Route : bAse {{}}\n")
    assert _bases(parse_directory(str(tmp_path), language="powershell", strict=True)) == []


def test_local_class_shadows_import_even_before_its_declaration(tmp_path: Path) -> None:
    path = tmp_path / "app.ps1"
    (tmp_path / "lib.psm1").write_text("class Base {}\n")
    path.write_text("using module ./lib.psm1\nclass Route : Base {}\nclass Base {}\n")
    assert not _bases(parse_directory(str(tmp_path), language="powershell", strict=True))
    path.write_text("using module ./lib.psm1\nclass Base {}\nclass Route : Base {}\n")
    assert _bases(parse_directory(str(tmp_path), language="powershell", strict=True)) == [
        ("app:Route", "app:Base", SourceLocation(str(path), 3, 3, 14, 18))
    ]


@pytest.mark.parametrize(
    "source",
    [
        "class Route : Base {}",
        "class Base {}\nclass BASE {}\nclass Route : Base {}",
        "class Base {}\nclass Route : Base {}\nclass ROUTE : Base {}",
        "class Route : IDisposable { [void] Dispose() {} }",
        "class Base {}\nclass Route : IDisposable, Base { [void] Dispose() {} }",
        "function Build { class Base {} }\nclass Route : Base {}",
        "class Route : Route {}",
        "using module ./lib.psm1\nusing module ./other.psm1\nclass Route : Base {}",
        "using module ./lib.psm1\nusing module ./missing.psm1\nclass Route : Base {}",
        "using module lib.psm1\nclass Route : Base {}",
        "using module ./lib.psm1\nclass Route : Base {}\nusing module ./other.psm1",
        "class Route : Base {}\nusing module ./lib.psm1",
    ],
)
def test_unknown_or_competing_names_do_not_become_parents(tmp_path: Path, source: str) -> None:
    (tmp_path / "app.ps1").write_text(source + "\n")
    (tmp_path / "lib.psm1").write_text("class Base {}\nclass IDisposable {}\n")
    (tmp_path / "other.psm1").write_text("class Base {}\n")
    graph = parse_directory(str(tmp_path), language="powershell", strict=True)
    assert "app:Route" in graph.nodes
    assert _bases(graph) == []


def test_qualified_type_recovery_never_binds_to_a_name_fragment(tmp_path: Path) -> None:
    path = tmp_path / "app.ps1"
    path.write_text("class System {}\nclass Exception {}\nclass Route : System.Exception {}\n")
    graph = parse_file(str(path))
    assert graph.parse_diagnostics
    assert _bases(graph) == []


def test_qualified_interface_diagnostic_keeps_an_intact_class_base(tmp_path: Path) -> None:
    path = tmp_path / "app.ps1"
    path.write_text(
        "class Base {}\nclass Route : Base, System.IDisposable { [void] Dispose() {} }\n"
    )
    graph = parse_file(str(path))
    assert graph.parse_diagnostics
    assert _bases(graph) == [("app:Route", "app:Base", SourceLocation(str(path), 2, 2, 14, 18))]
    with pytest.raises(ValueError):
        parse_file(str(path), strict=True)
