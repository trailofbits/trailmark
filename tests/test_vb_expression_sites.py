"""VB conversions, type expressions and arrays preserve calls in value positions."""

from pathlib import Path
from typing import Any

import pytest

from trailmark.models.edges import EdgeKind
from trailmark.models.nodes import TypeRef
from trailmark.parse import parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _sites(tmp_path: Path, source: str) -> list[dict[str, Any]]:
    path = tmp_path / "sample.vb"
    path.write_text(source)
    graph = parse_file(str(path), strict=True)
    sites = QueryEngine.from_graph(graph).call_sites("sample:App.Run")
    assert len(sites) == sum(e.kind == EdgeKind.CALLS for e in graph.edges)
    for site in sites:
        loc = site["location"]
        assert loc["start_line"] == loc["end_line"]
        line = source.splitlines()[loc["start_line"] - 1]
        assert line[loc["start_col"] : loc["end_col"]] == site["syntax"]
    return sites


@pytest.mark.parametrize(
    "cast",
    [
        "CBool",
        "CByte",
        "CChar",
        "CDate",
        "CDec",
        "CDbl",
        "CInt",
        "CLng",
        "CObj",
        "CSByte",
        "CShort",
        "CSng",
        "CStr",
        "CUInt",
        "CULng",
        "CUShort",
        "CType",
        "DirectCast",
        "TryCast",
    ],
)
def test_cast_keeps_only_the_value_call(tmp_path: Path, cast: str) -> None:
    suffix = ", Box()" if cast in {"CType", "DirectCast", "TryCast"} else ""
    sites = _sites(
        tmp_path,
        "Class Box\nEnd Class\n"
        "Module App\n Function Value() As Object\n  Return Nothing\n End Function\n"
        f" Function Run() As Object\n  Return {cast}(Value(){suffix})\n End Function\nEnd Module\n",
    )
    (value,) = sites
    assert value["syntax"] == "Value()"
    assert value["location"]["start_col"] == 10 + len(cast)
    assert value["bindings"] == [{"target_id": "sample:App.Value", "confidence": "inferred"}]


def test_escaped_qualified_and_longer_names_are_calls(tmp_path: Path) -> None:
    sites = _sites(
        tmp_path,
        """Module App
 Function [CInt](n As Integer) As Integer
  Return n + 10
 End Function
 Function CInteger(n As Integer) As Integer
  Return n + 20
 End Function
 Function Run() As Integer
  Return cInT(1) + [cInT](2) + App.CINT(3) + App.[CInt](4) + CInteger(5)
 End Function
End Module
""",
    )
    assert [(s["syntax"], s["bindings"][0]["target_id"]) for s in sites] == [
        ("[cInT](2)", "sample:App.CInt"),
        ("App.CINT(3)", "sample:App.CInt"),
        ("App.[CInt](4)", "sample:App.CInt"),
        ("CInteger(5)", "sample:App.CInteger"),
    ]


def test_get_type_accepts_type_operands_but_preserves_methods(tmp_path: Path) -> None:
    sites = _sites(
        tmp_path,
        """Class Pair(Of T, U)
End Class
Module App
 Function [GetType]() As Integer
  Return 7
 End Function
 Function Run() As Integer
  Dim obj As String = "x"
  Dim first = GetType(String)
  Dim second = gEtTyPe(Pair(Of String, Integer()))
  Dim third = GetType(Pair(Of ,))
  Dim actual = obj.GetType()
  Return [GetType]()
 End Function
End Module
""",
    )
    assert [s["syntax"] for s in sites] == ["obj.GetType()", "[GetType]()"]
    assert sites[0]["bindings"][0]["confidence"] == "uncertain"
    assert sites[1]["bindings"][0]["target_id"] == "sample:App.GetType"


def test_array_bounds_and_elements_preserve_only_real_constructors(tmp_path: Path) -> None:
    sites = _sites(
        tmp_path,
        """Class Box
 Public Mark As Integer
 Sub New(n As Integer)
  Mark = n
 End Sub
End Class
Module App
 Function Value() As Integer
  Return 1
 End Function
 Function Run() As Integer
  Dim many = New Box(Value()) {}
  Dim one = New Box(Value())
  Dim edited = New Box(Value()) With {.Mark = Value()}
  Dim elements = New Box() {New Box(Value())}
  Return many.Length + one.Mark + edited.Mark + elements.Length
 End Function
End Module
""",
    )
    assert [(s["location"]["start_line"], s["syntax"]) for s in sites] == [
        (12, "Value()"),
        (13, "New Box(Value())"),
        (13, "Value()"),
        (14, "New Box(Value()) With {.Mark = Value()}"),
        (14, "Value()"),
        (14, "Value()"),
        (15, "New Box(Value())"),
        (15, "Value()"),
    ]
    for site in sites:
        construction = site["syntax"].startswith("New")
        assert site["bindings"] == [
            {
                "target_id": "sample:Box.New" if construction else "sample:App.Value",
                "confidence": "inferred",
            }
        ]
        assert [arg["expression"] for arg in site["arguments"]] == (
            ["Value()"] if construction else []
        )


def test_rectangular_and_jagged_bounds_do_not_hide_collection_initializers(tmp_path: Path) -> None:
    sites = _sites(
        tmp_path,
        """Class Bag
 Inherits System.Collections.Generic.List(Of Integer)
 Sub New(x As Integer, y As Integer)
 End Sub
End Class
Module App
 Function Size() As Integer
  Return 1
 End Function
 Function Run() As Integer
  Dim grid = New Bag(Size(), 0 To Size()) {}
  Dim matrix = New Integer(,) {{Size()}}
  Dim rows = New Integer()() {New Integer() {Size()}}
  Dim bag = New Bag(Size(), Size()) From {Size()}
  Return grid.Length + matrix.Length + rows.Length + bag.Count
 End Function
End Module
""",
    )
    assert [(s["location"]["start_line"], s["location"]["start_col"]) for s in sites] == [
        (11, 21),
        (11, 34),
        (12, 32),
        (13, 45),
        (14, 12),
        (14, 20),
        (14, 28),
        (14, 42),
    ]
    assert sites[4]["syntax"] == "New Bag(Size(), Size()) From {Size()}"
    assert sites[4]["bindings"][0]["target_id"] == "sample:Bag.New"
    assert [a["expression"] for a in sites[4]["arguments"]] == ["Size()", "Size()"]


def test_an_array_has_no_exception_constructor_type_hint(tmp_path: Path) -> None:
    path = tmp_path / "sample.vb"
    # Throwing the array itself is a type error, but its syntax is unambiguous.
    path.write_text(
        "Imports System\nModule App\n Sub Run()\n  Throw New Exception() {}\n End Sub\n"
        " Sub Real()\n  Throw New Exception()\n End Sub\nEnd Module\n"
    )
    graph = parse_file(str(path), strict=True)
    assert graph.nodes["sample:App.Run"].exception_events[0].types == ()
    assert graph.nodes["sample:App.Real"].exception_events[0].types == (TypeRef("Exception"),)
