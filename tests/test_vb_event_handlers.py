"""VB event subscriptions evaluate their operands and defer callback execution."""

from pathlib import Path

import pytest

from trailmark.parse import parse_file
from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast

_SAMPLE = """Class Emitter
    Public Event Shown As System.Action
    Public Sub Close()
        System.Console.Write("C")
    End Sub
End Class
Module Wiring
    Public Sub Wire(form As Emitter)
        {statements}
        AfterHook()
    End Sub
    Private Sub AfterHook()
        System.Console.Write("A")
    End Sub
    Private Sub OnShown()
        System.Console.Write("H")
    End Sub
    Private Function Source(form As Emitter) As Emitter
        System.Console.Write("E")
        Return form
    End Function
    Private Function Receiver(form As Emitter) As Emitter
        System.Console.Write("R")
        Return form
    End Function
    Private Function Make() As System.Action
        System.Console.Write("M")
        Return AddressOf OnShown
    End Function
    Private Sub AddHandlerHelper()
        System.Console.Write("B")
    End Sub
    Private Sub RemoveHandlerHelper()
        System.Console.Write("D")
    End Sub
    Private Function AddressOfFactory() As System.Action
        Return AddressOf OnShown
    End Function
    Private Function SubFactory() As System.Action
        Return AddressOf OnShown
    End Function
    Private Sub Callback()
        System.Console.Write("L")
    End Sub
End Module
"""

_OWNER = "sample:Wiring.Wire"


def _program(statements: str) -> str:
    return _SAMPLE.format(statements=statements)


def _inspect(tmp_path: Path, statements: str) -> QueryEngine:
    path = tmp_path / "sample.vb"
    path.write_text(_program(statements))
    engine = QueryEngine.from_directory(str(tmp_path), language="vb")
    assert not engine.parse_diagnostics()
    assert not engine.attack_surface()
    return engine


_MULTILINE = """AddHandler form.Shown,
            Sub()
                OnShown()
                form.Close()
            End Sub"""

_LOOP = """Dim items As Integer() = {1, 2}
        AddHandler form.Shown, Sub()
            For i As Integer = 1 To 2
                form.Close()
            Next
            For Each item In items
                OnShown()
            Next
        End Sub"""

_PREFIXES = """AddHandlerHelper()
        RemoveHandlerHelper()
        AddHandler form.Shown, AddressOfFactory()
        RemoveHandler form.Shown, SubFactory()
        AddHandler form.Shown, Sub() Callback()"""

_DOUBLE = """AddHandler form.Shown, Sub() OnShown()
        AddHandler form.Shown, Sub() form.Close()"""
_READ = """Dim key As Integer = 4
        Dim read As System.Func(Of Integer) = Function() key"""
_RECEIVER = "Source(form).Shown, AddressOf Receiver(form).Close"
_LOCAL = """Dim work As System.Action = AddressOf OnShown
        AddHandler form.Shown, work
        RemoveHandler form.Shown, work"""
_MALFORMED = [
    "AddHandler form.Shown AddressOf OnShown",
    "RemoveHandler , AddressOf OnShown",
    "AddHandler form.Shown, AddressOf",
]


def _sites(engine: QueryEngine, owner: str = _OWNER) -> list[tuple[str, int, int, str]]:
    summary = []
    for site in engine.call_sites(owner):
        assert site["caller_id"] == owner
        (binding,) = site["bindings"]
        target = binding["target_id"]
        loc = site["location"]
        syntax = site["syntax"]
        if site["execution"] == "deferred":
            assert site["gaps"] == ("deferred_execution",)
            assert binding["confidence"] == "uncertain"
            assert not syntax
        else:
            assert site["execution"] == "call"
            assert syntax
            assert loc["end_line"] == loc["start_line"]
            assert loc["end_col"] == loc["start_col"] + len(syntax)
            assert binding["confidence"] == (
                "uncertain" if target.startswith("proxy.") else "inferred"
            )
        summary.append((syntax, loc["start_line"], loc["start_col"], target))
    return summary


def _after(line: int) -> tuple[str, int, int, str]:
    return "AfterHook()", line, 8, "sample:Wiring.AfterHook"


@pytest.mark.parametrize(
    "statement",
    [
        "AddHandler form.Shown, AddressOf OnShown",
        "AddHandler form.Shown, _\n            AddressOf OnShown",
        "AddHandler form.Shown, AddressOf OnShown\n"
        "        RemoveHandler form.Shown, AddressOf OnShown",
        _LOCAL,
    ],
)
def test_handler_references_are_not_invocations(tmp_path: Path, statement: str) -> None:
    engine = _inspect(tmp_path, statement)
    assert _sites(engine) == [_after(10 + statement.count("\n"))]
    assert not engine.callers_of("sample:Wiring.OnShown")


def test_both_operands_evaluate_functions_on_add_and_remove(tmp_path: Path) -> None:
    engine = _inspect(tmp_path, f"aDdHaNdLeR {_RECEIVER}\n        rEmOvEhAnDlEr {_RECEIVER}")
    assert _sites(engine) == [
        ("Source(form)", 9, 19, "sample:Wiring.Source"),
        ("Receiver(form)", 9, 49, "sample:Wiring.Receiver"),
        ("Source(form)", 10, 22, "sample:Wiring.Source"),
        ("Receiver(form)", 10, 52, "sample:Wiring.Receiver"),
        _after(11),
    ]
    for site in engine.call_sites(_OWNER)[:-1]:
        assert [arg["expression"] for arg in site["arguments"]] == ["form"]


def test_delegate_factory_calls_keep_distinct_sites(tmp_path: Path) -> None:
    engine = _inspect(tmp_path, "AddHandler form.Shown, Make() : RemoveHandler form.Shown, Make()")
    assert _sites(engine) == [
        ("Make()", 9, 31, "sample:Wiring.Make"),
        ("Make()", 9, 66, "sample:Wiring.Make"),
        _after(10),
    ]
    assert not engine.callers_of("sample:Wiring.OnShown")


def test_delegate_creation_preserves_nested_receiver_call(tmp_path: Path) -> None:
    constructor = "New Action(AddressOf Receiver(form).Close)"
    engine = _inspect(tmp_path, "AddHandler form.Shown, " + constructor)
    assert _sites(engine) == [
        (constructor, 9, 31, f"proxy.unresolved:{_OWNER}._constructor_.Action"),
        ("Receiver(form)", 9, 52, "sample:Wiring.Receiver"),
        _after(10),
    ]
    (arg,) = engine.call_sites(_OWNER)[0]["arguments"]
    assert arg["expression"] == "AddressOf Receiver(form).Close"


def test_multiline_handler_owns_body_after_implicit_continuation(tmp_path: Path) -> None:
    engine = _inspect(tmp_path, _MULTILINE)
    offset = _program(_MULTILINE).encode().index(b"Sub()")
    callback = f"{_OWNER}.<lambda>@{offset}"
    for query in (engine, QueryEngine.from_snapshot(engine.to_snapshot())):
        assert _sites(query) == [("", 10, 12, callback), _after(14)]
        (caller,) = query.callers_of("sample:Wiring.OnShown")
        assert caller["id"] == callback
        assert caller["location"] == {
            "file_path": str(tmp_path / "sample.vb"),
            "start_line": 10,
            "start_col": 12,
            "end_line": 13,
            "end_col": 19,
        }
        assert _sites(query, callback) == [
            ("OnShown()", 11, 16, "sample:Wiring.OnShown"),
            (
                "form.Close()",
                12,
                16,
                f"proxy.unresolved:{_OWNER}._lambda_@{offset}._dynamic_.form.Close",
            ),
        ]


def test_distinct_inline_handlers_do_not_share_a_body(tmp_path: Path) -> None:
    engine = _inspect(tmp_path, _DOUBLE)
    first = f"{_OWNER}.<lambda>@215"
    second = f"{_OWNER}.<lambda>@262"
    assert _sites(engine) == [("", 9, 31, first), ("", 10, 31, second), _after(11)]
    assert _sites(engine, first) == [("OnShown()", 9, 37, "sample:Wiring.OnShown")]
    assert _sites(engine, second) == [
        ("form.Close()", 10, 37, f"proxy.unresolved:{_OWNER}._lambda_@262._dynamic_.form.Close")
    ]


@pytest.mark.parametrize("body", ["Call OnShown()", "OnShown", "form.Close"])
def test_single_line_sub_uses_call_statement_semantics(tmp_path: Path, body: str) -> None:
    engine = _inspect(tmp_path, f"AddHandler form.Shown, Sub() {body}")
    callback = f"{_OWNER}.<lambda>@215"
    assert _sites(engine) == [("", 9, 31, callback), _after(10)]
    target = (
        f"proxy.unresolved:{_OWNER}._lambda_@215._dynamic_.form.Close"
        if body == "form.Close"
        else "sample:Wiring.OnShown"
    )
    assert _sites(engine, callback) == [
        (body.removeprefix("Call "), 9, 42 if body.startswith("Call ") else 37, target)
    ]


def test_single_line_function_returning_a_value_has_no_calls(tmp_path: Path) -> None:
    engine = _inspect(tmp_path, _READ)
    callback = f"{_OWNER}.<lambda>@261"
    assert _sites(engine) == [("", 10, 46, callback), _after(11)]
    assert not engine.call_sites(callback)


def test_handler_keywords_leave_longer_identifiers_intact(tmp_path: Path) -> None:
    engine = _inspect(tmp_path, _PREFIXES)
    callback = f"{_OWNER}.<lambda>@369"
    assert _sites(engine) == [
        ("AddHandlerHelper()", 9, 8, "sample:Wiring.AddHandlerHelper"),
        ("RemoveHandlerHelper()", 10, 8, "sample:Wiring.RemoveHandlerHelper"),
        ("AddressOfFactory()", 11, 31, "sample:Wiring.AddressOfFactory"),
        ("SubFactory()", 12, 34, "sample:Wiring.SubFactory"),
        ("", 13, 31, callback),
        _after(14),
    ]
    assert _sites(engine, callback) == [("Callback()", 13, 37, "sample:Wiring.Callback")]


def test_form_identifier_and_real_for_loops_coexist(tmp_path: Path) -> None:
    engine = _inspect(tmp_path, _LOOP)
    callback = f"{_OWNER}.<lambda>@255"
    assert _sites(engine) == [("", 10, 31, callback), _after(18)]
    assert _sites(engine, callback) == [
        ("form.Close()", 12, 16, f"proxy.unresolved:{_OWNER}._lambda_@255._dynamic_.form.Close"),
        ("OnShown()", 15, 16, "sample:Wiring.OnShown"),
    ]
    graph = parse_file(str(tmp_path / "sample.vb"), language="vb")
    assert not graph.nodes[_OWNER].branches
    assert [(b.condition, b.location.start_line) for b in graph.nodes[callback].branches] == [
        ("for_statement", 11),
        ("for_each_statement", 14),
    ]


@pytest.mark.parametrize("statement", _MALFORMED)
def test_invalid_handler_statement_still_reports_syntax(tmp_path: Path, statement: str) -> None:
    path = tmp_path / "sample.vb"
    path.write_text(_program(statement))
    assert parse_file(str(path), language="vb").parse_diagnostics
