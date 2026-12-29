"""VB implementation clauses belong to the declaration, outside its type and body."""

from pathlib import Path

import pytest

from trailmark.models.edges import EdgeKind
from trailmark.parse import parse_file
from trailmark.parsers.vb.parser import VisualBasicParser
from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast

_SOURCE = """Interface ISink
    Sub Write(value As Integer)
    Function Read(value As Integer) As Integer
    Property Item(index As Integer) As Integer
    Property Title As String
End Interface
Interface ILog
    Sub Record(value As Integer)
End Interface
Class Worker
    Implements ISink, ILog
    Public Sub Push(value As Integer) Implements ISink.Write, ILog.Record
        Save(value)
    End Sub
    Public Function Fetch(value As Integer) As Integer Implements ISink.Read
        Return Transform(value)
    End Function
    Public Property Cell(index As Integer) As Integer Implements ISink.Item
        Get
            Return Fetch(index)
        End Get
        Set(value As Integer)
            Push(value)
        End Set
    End Property
    Public Property Label As String = "seed" Implements ISink.Title
    Private saved As Integer
    Private Sub Save(value As Integer)
        saved = value
    End Sub
    Private Function Transform(value As Integer) As Integer
        Return saved + value
    End Function
End Class
"""

_MULTIPLE = (
    _SOURCE.replace(
        "    Sub Record(value As Integer)",
        """    Sub Record(value As Integer)
    Function Lookup(value As Integer) As Integer
    Property Slot(index As Integer) As Integer
    Property Name As String""",
    )
    .replace("ISink.Read", "ISink.Read, ILog.Lookup")
    .replace("ISink.Item", "ISink.Item, ILog.Slot")
    .replace("ISink.Title", "ISink.Title, ILog.Name")
)

_QUALIFIED = """Namespace Contracts
    Interface IStep(Of T)
        Function Measure(value As T) As T
        ReadOnly Property [Error] As String
    End Interface
End Namespace
Structure Worker
    Implements Global.Contracts.IStep(Of Integer)
    Private Function Compute(value As Integer) As Integer _
        iMpLeMeNtS Global.Contracts.IStep(Of Integer).Measure
        Return Echo(value)
    End Function
    ReadOnly Property [Error] As String Implements Global.Contracts.IStep(Of Integer).Error
        Get
            Return "ok"
        End Get
    End Property
    Private Function Echo(value As Integer) As Integer
        Return value
    End Function
End Structure
"""


@pytest.mark.parametrize("implemented", [False, True])
def test_member_clauses_preserve_exact_owners_and_call_sites(
    tmp_path: Path, implemented: bool
) -> None:
    path = tmp_path / "sample.vb"
    path.write_text(_SOURCE if implemented else _SOURCE.replace(" Implements ", " 'Implements "))
    graph = parse_file(str(path), "vb")
    assert not graph.parse_diagnostics
    assert {
        (edge.source_id, edge.target_id, edge.location.start_line, edge.location.start_col)
        for edge in graph.edges
        if edge.kind == EdgeKind.IMPLEMENTS and edge.location
    } == (
        {
            ("sample:Worker", "sample:ISink", 11, 15),
            ("sample:Worker", "sample:ILog", 11, 22),
        }
        if implemented
        else set()
    )
    assert {
        edge.target_id
        for edge in graph.edges
        if edge.kind == EdgeKind.CONTAINS and edge.source_id == "sample:Worker"
    } == {
        "sample:Worker.Push",
        "sample:Worker.Fetch",
        "sample:Worker.Cell.get",
        "sample:Worker.Cell.set",
        "sample:Worker.Save",
        "sample:Worker.Transform",
    }
    engine = QueryEngine.from_directory(str(tmp_path), language="vb", strict=True)
    assert not engine.attack_surface()
    assert len([e for e in graph.edges if e.kind == EdgeKind.CALLS]) == 4
    for method, line, arguments, result, callee, expression, row, column in (
        ("Push", 12, ["value"], None, "Save", "Save(value)", 13, 8),
        ("Fetch", 15, ["value"], "Integer", "Transform", "Transform(value)", 16, 15),
        ("Cell.get", 19, ["index"], "Integer", "Fetch", "Fetch(index)", 20, 19),
        ("Cell.set", 22, ["index", "value"], None, "Push", "Push(value)", 23, 12),
    ):
        ident = f"sample:Worker.{method}"
        unit = graph.nodes[ident]
        assert (unit.location.start_line, unit.location.end_line) == (line, line + 3)
        assert [p.name for p in unit.parameters] == arguments
        assert all(p.type_ref and p.type_ref.name == "Integer" for p in unit.parameters)
        assert (unit.return_type.name if unit.return_type else None) == result
        (site,) = engine.call_sites(ident)
        assert site["caller_id"] == ident
        assert site["syntax"] == expression and not site["gaps"]
        assert site["bindings"] == [
            {"target_id": f"sample:Worker.{callee}", "confidence": "inferred"}
        ]
        assert site["location"] == {
            "file_path": str(path),
            "start_line": row,
            "end_line": row,
            "start_col": column,
            "end_col": column + len(expression),
        }


def test_qualified_generic_implementation_and_keyword_member(tmp_path: Path) -> None:
    path = tmp_path / "sample.vb"
    path.write_text(_QUALIFIED)
    graph = parse_file(str(path), "vb")
    assert not graph.parse_diagnostics
    for method, typ, row in (("Compute", "Integer", 9), ("Error.get", "String", 14)):
        unit = graph.nodes[f"sample:Worker.{method}"]
        assert unit.return_type and unit.return_type.name == typ
        assert unit.location.start_line == row
    (call,) = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert (call.source_id, call.target_id) == ("sample:Worker.Compute", "sample:Worker.Echo")
    assert call.location and call.location.start_line == 11 and call.location.start_col == 15
    (edge,) = [e for e in graph.edges if e.kind == EdgeKind.IMPLEMENTS]
    assert (edge.source_id, edge.target_id) == (
        "sample:Worker",
        "sample:Global.Contracts.IStep(Of Integer)",
    )
    assert edge.location and edge.location.start_line == 8


@pytest.mark.parametrize(
    "clause",
    [
        "ISink.Write,\n          ILog.Record",
        "ISink.Write, _\n          ILog.Record",
        "ISink.Write, ILog.\n          Record",
    ],
)
def test_continued_member_list_stays_on_the_method(tmp_path: Path, clause: str) -> None:
    path = tmp_path / "sample.vb"
    path.write_text(_SOURCE.replace("ISink.Write, ILog.Record", clause))
    engine = QueryEngine.from_directory(str(tmp_path), language="vb")
    assert not engine.parse_diagnostics()
    (site,) = engine.call_sites("sample:Worker.Push")
    assert site["location"]["start_line"] == 14
    assert site["bindings"] == [{"target_id": "sample:Worker.Save", "confidence": "inferred"}]


def test_member_implementation_can_omit_empty_parentheses(tmp_path: Path) -> None:
    path = tmp_path / "sample.vb"
    path.write_text("""Interface IStuff
    Sub Work()
    Function Read() As Integer
End Interface
Class Handler
    Implements IStuff
    Private Sub Act Implements IStuff.Work
        Count()
    End Sub
    Private Function Count As Integer Implements IStuff.Read
        Return 17
    End Function
End Class
""")
    graph = parse_file(str(path), "vb")
    assert not graph.parse_diagnostics
    assert not graph.nodes["sample:Handler.Act"].parameters
    count = graph.nodes["sample:Handler.Count"]
    assert not count.parameters and count.return_type and count.return_type.name == "Integer"
    assert [(e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.CALLS] == [
        ("sample:Handler.Act", "sample:Handler.Count")
    ]


@pytest.mark.parametrize("bad", ["ISink", "ISink.", "ISink.Read,", "ISink.Read()"])
def test_missing_member_or_extra_arguments_remain_diagnostic(tmp_path: Path, bad: str) -> None:
    path = tmp_path / "sample.vb"
    path.write_text(_SOURCE.replace("ISink.Read", bad))
    graph = parse_file(str(path), "vb")
    assert graph.parse_diagnostics
    assert "sample:Worker.Transform" in graph.nodes


def test_interface_receiver_does_not_acquire_an_implementation_alias(tmp_path: Path) -> None:
    path = tmp_path / "sample.vb"
    path.write_text(
        _SOURCE
        + """Module Caller
    Function Invoke(sink As ISink) As Integer
        Return sink.Read(7)
    End Function
End Module
"""
    )
    engine = QueryEngine.from_directory(str(tmp_path), language="vb", strict=True)
    (site,) = engine.call_sites("sample:Caller.Invoke")
    assert site["syntax"] == "sink.Read(7)"
    (binding,) = site["bindings"]
    assert binding["confidence"] == "uncertain"
    assert binding["target_id"].startswith("proxy.unresolved:")
    assert not engine.call_sites("sample:ISink.Read")
    assert [r["id"] for r in engine.callers_of("sample:Worker.Fetch")] == ["sample:Worker.Cell.get"]


def test_member_targets_stay_separate_from_heritage_in_the_grammar() -> None:
    tree = VisualBasicParser()._parser.parse(_MULTIPLE.encode())
    assert not tree.root_node.has_error
    worker = tree.root_node.named_children[-1].named_children[0]
    heritage = worker.child_by_field_name("implements")
    assert heritage and heritage.type == "implements_clause"
    assert [child.text for child in heritage.named_children] == [b"ISink", b"ILog"]
    found = {}
    for child in worker.named_children:
        clause = child.child_by_field_name("implements")
        if clause is None:
            continue
        name = child.child_by_field_name("name")
        assert name and clause.type == "member_implements_clause"
        targets = []
        for item in clause.named_children:
            member = item.child_by_field_name("member")
            assert member and item.type == "interface_member_specifier"
            targets.append((item.text, member.text))
        found[name.text] = targets
    assert found == {
        b"Push": [(b"ISink.Write", b"Write"), (b"ILog.Record", b"Record")],
        b"Fetch": [(b"ISink.Read", b"Read"), (b"ILog.Lookup", b"Lookup")],
        b"Cell": [(b"ISink.Item", b"Item"), (b"ILog.Slot", b"Slot")],
        b"Label": [(b"ISink.Title", b"Title"), (b"ILog.Name", b"Name")],
    }


@pytest.mark.parametrize(
    "spelling", ["Implements[ISink].Read", "Implements _\n            ISink.Read"]
)
def test_implementation_keyword_boundary(tmp_path: Path, spelling: str) -> None:
    path = tmp_path / "sample.vb"
    path.write_text(_SOURCE.replace("Implements ISink.Read", spelling))
    graph = parse_file(str(path), "vb")
    assert not graph.parse_diagnostics
    result = graph.nodes["sample:Worker.Fetch"].return_type
    assert result and result.name == "Integer"
    path.write_text(_SOURCE.replace("Implements ISink.Read", "ImplementsISink.Read"))
    assert parse_file(str(path), "vb").parse_diagnostics
