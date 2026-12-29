"""VB.NET operator declarations own their bodies independently of expression dispatch."""

from pathlib import Path

import pytest

from trailmark.models.edges import EdgeConfidence, EdgeKind
from trailmark.models.nodes import NodeKind, SourceLocation, TypeRef
from trailmark.parse import parse_file

pytestmark = pytest.mark.mutation_fast


@pytest.mark.parametrize("reverse", [False, True])
def test_conversion_overloads_keep_signatures_and_body_calls(tmp_path: Path, reverse: bool) -> None:
    path = tmp_path / "sample.vb"
    read = (
        " Public Shared Widening Operator CType(p As Packet) As Integer\n"
        "  Return Project(p)\n End Operator\n"
    )
    write = (
        " Public Shared Narrowing Operator CType(n As Integer) As Packet\n"
        "  Return Build(n)\n End Operator\n"
    )
    path.write_text(
        "Structure Packet\n Public Code As Integer\n"
        + (write + read if reverse else read + write)
        + " Shared Function Project(p As Packet) As Integer\n  Return p.Code\n End Function\n"
        " Private Shared Function Build(n As Integer) As Packet\n  Return Nothing\n End Function\n"
        " Shared Function ReadCode(p As Packet) As Integer\n  Return p\n End Function\n"
        "End Structure\n"
    )
    graph = parse_file(str(path))
    assert not graph.parse_diagnostics
    owner = "sample:Packet"
    first, second = (6, 3) if reverse else (3, 6)
    expected = [
        (first, "p", "Packet", "Integer", "Project"),
        (second, "n", "Integer", "Packet", "Build"),
    ]
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert len(calls) == 2
    for line, arg, source, target, helper in expected:
        ident = f"{owner}.Operator CType@{line}_1"
        unit = graph.nodes[ident]
        assert unit.kind == NodeKind.METHOD and unit.name == "Operator CType"
        assert unit.location == SourceLocation(str(path), line, line + 3, 1, 0)
        assert [(p.name, p.type_ref) for p in unit.parameters] == [(arg, TypeRef(source))]
        assert unit.return_type == TypeRef(target)
        assert dict(unit.attributes)["vb_shared"] is True
        assert [
            e.source_id for e in graph.edges if e.kind == EdgeKind.CONTAINS and e.target_id == ident
        ] == [owner]
        (call,) = [e for e in calls if e.source_id == ident]
        assert call.target_id == f"{owner}.{helper}"
        assert call.confidence == EdgeConfidence.INFERRED
        end = 9 + len(f"{helper}({arg})")
        assert call.location == SourceLocation(str(path), line + 1, line + 1, 9, end)


def test_comparisons_keep_explicit_calls_but_do_not_choose_overloads(tmp_path: Path) -> None:
    path = tmp_path / "sample.vb"
    path.write_text("""Class Key
 Public Shared Operator =(a As Key, b As Key) As Boolean
  Return Same(a, b)
 End Operator
 Public Shared Operator <>(a As Key, b As Key) As Boolean
  Return Not Same(a, b)
 End Operator
 Private Shared Function Same(a As Key, b As Key) As Boolean
  Return a Is b
 End Function
 Private Shared Function Same(n As Integer) As Boolean
  Return n = 0
 End Function
 Shared Function Test(a As Key, b As Key) As Boolean
  Return a = b
 End Function
End Class
""")
    graph = parse_file(str(path))
    assert not graph.parse_diagnostics
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert len(calls) == 2
    for symbol, line, col in [("=", 3, 9), ("<>", 6, 13)]:
        ident = f"sample:Key.Operator {symbol}"
        assert [p.name for p in graph.nodes[ident].parameters] == ["a", "b"]
        assert graph.nodes[ident].return_type == TypeRef("Boolean")
        (call,) = [e for e in calls if e.source_id == ident]
        assert call.location == SourceLocation(str(path), line, line, col, col + 10)
        assert call.confidence == EdgeConfidence.UNCERTAIN
        assert graph.nodes[call.target_id].kind == NodeKind.PROXY
        assert dict(call.attributes)["raw_target"] == f"{ident}.<dynamic>.Same"
    assert "sample:Key.Test" in graph.nodes


def test_explicit_conversion_syntax_does_not_select_an_operator(tmp_path: Path) -> None:
    path = tmp_path / "sample.vb"
    path.write_text("""Class Box
 Public Shared OperatorCount As Integer
 Public Shared Widening Operator CType(b As Box) As Integer
  Return 1
 End Operator
 Shared Function Observe(b As Box) As Box
  Return b
 End Function
 Shared Function Unpack(b As Box) As Integer
  Return CType(Observe(b), Integer)
 End Function
End Class
""")
    graph = parse_file(str(path))
    assert not graph.parse_diagnostics
    assert "sample:Box.Operator CType" in graph.nodes
    assert [
        (e.source_id, e.target_id)
        for e in graph.edges
        if e.kind == EdgeKind.CALLS and graph.nodes[e.target_id].kind != NodeKind.PROXY
    ] == [("sample:Box.Unpack", "sample:Box.Observe")]


@pytest.mark.parametrize(
    ("symbol", "extra"),
    [("Not", ""), ("mOd", ", y As Box"), ("<<", ", n As Integer"), ("\\", ", y As Box")],
)
def test_operator_symbols_preserve_spelling(tmp_path: Path, symbol: str, extra: str) -> None:
    path = tmp_path / "sample.vb"
    path.write_text(
        "Class Box\n"
        f" Public Shared Operator {symbol}(x As Box{extra}) As Box\n"
        "  Return x\n End Operator\nEnd Class\n"
    )
    graph = parse_file(str(path))
    assert not graph.parse_diagnostics
    assert graph.nodes[f"sample:Box.Operator {symbol}"].name == f"Operator {symbol}"


@pytest.mark.parametrize(
    ("owner", "symbol"),
    [("Class", "AndAlso"), ("Class", "OrElse"), ("Class", ""), ("Module", "+"), ("Interface", "+")],
)
def test_invalid_operator_does_not_create_a_method(tmp_path: Path, owner: str, symbol: str) -> None:
    path = tmp_path / "sample.vb"
    path.write_text(
        f"{owner} Box\n Public Shared Operator {symbol}(a As Box, b As Box) As Box\n"
        f"  Return a\n End Operator\nEnd {owner}\n"
    )
    graph = parse_file(str(path))
    assert graph.parse_diagnostics
    assert not any(unit.kind == NodeKind.METHOD for unit in graph.nodes.values())
