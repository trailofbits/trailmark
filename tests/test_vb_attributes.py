"""Inline and continued Visual Basic attributes keep their declaration owners."""

from pathlib import Path

import pytest

from trailmark.analysis._entrypoint_declarations import DeclarationCache
from trailmark.analysis.entrypoints import detect_entrypoints
from trailmark.models.edges import EdgeConfidence, EdgeKind
from trailmark.models.nodes import Parameter, TypeRef
from trailmark.parse import parse_file

pytestmark = pytest.mark.mutation_fast


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("method", ["", "<Marker>\n  ", "<Marker> ", "<Marker> _\n  "])
@pytest.mark.parametrize(
    "parameter",
    ["", "<Marker> ", '<Marker("p")> ', "<Marker, Other> ", "<Marker> _\n   ", "<Marker>\n   "],
)
def test_attribute_placement(tmp_path: Path, newline: str, method: str, parameter: str) -> None:
    source = f"""Public Class Rows
  {method}Public Shared Function Handle({parameter}ByVal value As String, extra As String) As String
    Return Pick(value)
  End Function
  Private Shared Function Pick(s As String) As String
    Return s
  End Function
End Class
"""
    path = tmp_path / "App.vb"
    path.write_bytes(source.replace("\n", newline).encode())
    graph = parse_file(str(path), "vb")
    assert not graph.parse_diagnostics
    unit = graph.nodes["App:Rows.Handle"]
    assert unit.parameters == (
        Parameter("value", TypeRef("String")),
        Parameter("extra", TypeRef("String")),
    )
    assert unit.location.start_line == 2
    assert DeclarationCache().decorators(unit) == (["[Marker]"] if method else [])
    assert [
        (edge.source_id, edge.target_id, edge.confidence, edge.location.start_line)
        for edge in graph.edges
        if edge.kind == EdgeKind.CALLS and edge.location
    ] == [
        (
            "App:Rows.Handle",
            "App:Rows.Pick",
            EdgeConfidence.INFERRED,
            3 + method.count("\n") + parameter.count("\n"),
        )
    ]


def test_function_marker_belongs_only_to_the_method(tmp_path: Path) -> None:
    path = tmp_path / "App.vb"
    path.write_text("""Public Class Routes
  <FunctionName("run")> Public Shared Sub Run(<Input("id")> value As String)
  End Sub
  Public Shared Sub Other(<Marker("other")> value As String)
  End Sub
End Class
""")
    graph = parse_file(str(path), "vb")
    assert not graph.parse_diagnostics
    assert set(detect_entrypoints(graph, str(tmp_path))) == {"App:Routes.Run"}
    cache = DeclarationCache()
    assert cache.decorators(graph.nodes["App:Routes.Run"]) == ['[FunctionName("run")]']
    assert cache.decorators(graph.nodes["App:Routes.Other"]) == []


@pytest.mark.parametrize("marker", ["<Input", "<Input(>", "<Input,>", "<Input()>:"])
def test_damaged_parameter_attribute_still_reports_an_error(tmp_path: Path, marker: str) -> None:
    path = tmp_path / "App.vb"
    path.write_text(
        f"Public Class Rows\n  Public Sub Run({marker} value As String)\n  End Sub\nEnd Class\n"
    )
    assert parse_file(str(path), "vb").parse_diagnostics
