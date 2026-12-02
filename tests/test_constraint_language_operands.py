"""Reviewed operand shapes and explicit-claim smoke tests for runtime frontends."""

from pathlib import Path

import pytest

from tests.test_constraint_operands import _source_at
from trailmark.models.constraints import (
    ArgumentRef,
    ConstraintEvidence,
    ConstraintLiteral,
    ConstraintPredicate,
)
from trailmark.parse import parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast

type _Expected = tuple[str, str | None, tuple[tuple[str, str | None, str], ...]]

_OPERANDS = [
    (
        "typescript",
        "ts",
        "function caller(obj: any, xs: any[]) { return obj.target(7, ...xs); }",
        ("obj.target(7, ...xs)", "obj", (("positional", None, "7"), ("unpacked", None, "...xs"))),
    ),
    (
        "lua",
        "lua",
        "function caller(obj) return obj:target(7,9) end",
        ("obj:target(7,9)", "obj", (("positional", None, "7"), ("positional", None, "9"))),
    ),
    (
        "bash",
        "sh",
        "caller() { target 7 9; }",
        ("target 7 9", None, (("positional", None, "7"), ("positional", None, "9"))),
    ),
    (
        "powershell",
        "ps1",
        "function Caller { Target 7 -Label 9 }",
        (
            "Target 7 -Label 9",
            None,
            (("positional", None, "7"), ("implicit", None, "-Label"), ("positional", None, "9")),
        ),
    ),
    (
        "vb",
        "vb",
        "Module App\nSub Caller()\ntarget(7, label:=9)\nEnd Sub\nEnd Module\n",
        ("target(7, label:=9)", None, (("positional", None, "7"), ("named", "label", "9"))),
    ),
    (
        "r",
        "R",
        "caller <- function() target(7, label = 9)",
        ("target(7, label = 9)", None, (("positional", None, "7"), ("named", "label", "9"))),
    ),
    (
        "aiken",
        "ak",
        "fn caller() { target(7, label: 9) }",
        ("target(7, label: 9)", None, (("positional", None, "7"), ("named", "label", "9"))),
    ),
    (
        "lean",
        "lean",
        "def caller := target 7 (label := 9)\n",
        ("target 7 (label := 9)", None, (("positional", None, "7"), ("named", "label", "9"))),
    ),
    (
        "julia",
        "jl",
        "caller() = target(7; label=9)\n",
        ("target(7; label=9)", None, (("positional", None, "7"), ("named", "label", "9"))),
    ),
    (
        "cairo",
        "cairo",
        "fn caller() { target(7, 9); }",
        ("target(7, 9)", None, (("positional", None, "7"), ("positional", None, "9"))),
    ),
    (
        "circom",
        "circom",
        "function caller() { return target(7, 9); }",
        ("target(7, 9)", None, (("positional", None, "7"), ("positional", None, "9"))),
    ),
    (
        "sway",
        "sw",
        "script;\nfn caller() { target(7, 9); }",
        ("target(7, 9)", None, (("positional", None, "7"), ("positional", None, "9"))),
    ),
    (
        "rego",
        "rego",
        "package app\ncaller { target(7, 9) }\n",
        ("target(7, 9)", None, (("positional", None, "7"), ("positional", None, "9"))),
    ),
]

_SMOKES = [
    (
        "typescript",
        "ts",
        "function target(value: number) {return value;} function caller() {return target(9);}",
    ),
    (
        "lua",
        "lua",
        "function target(value) return value end\nfunction caller() return target(9) end",
    ),
    ("bash", "sh", "target() { :; }\ncaller() { target 9; }"),
    (
        "powershell",
        "ps1",
        "function Target { param($value)\n$value }\nfunction Caller { Target 9 }",
    ),
    (
        "vb",
        "vb",
        "Module App\nFunction target(value As Integer) As Integer\nReturn value\nEnd Function\n"
        "Sub caller()\ntarget(9)\nEnd Sub\nEnd Module\n",
    ),
    ("r", "R", "target <- function(value) value\ncaller <- function() target(9)"),
    ("aiken", "ak", "fn target(value: Int) { value }\nfn caller() { target(9) }"),
    ("lean", "lean", "def target (value : Nat) := value\ndef caller := target 9\n"),
    ("julia", "jl", "target(value) = value\ncaller() = target(9)\n"),
    (
        "cairo",
        "cairo",
        "fn target(value: felt252) -> felt252 { value }\nfn caller() { target(9); }",
    ),
    (
        "circom",
        "circom",
        "function target(value) { return value; }\nfunction caller() { return target(9); }",
    ),
    ("sway", "sw", "script;\nfn target(value: u64) -> u64 { value }\nfn caller() { target(9); }"),
    ("rego", "rego", "package app\ntarget(value) = value { true }\ncaller { target(9) }\n"),
]


@pytest.mark.parametrize(("language", "extension", "source", "expected"), _OPERANDS)
def test_runtime_operand_shapes(
    tmp_path: Path, language: str, extension: str, source: str, expected: _Expected
) -> None:
    path = tmp_path / f"app.{extension}"
    path.write_text(source)
    graph = parse_file(str(path), language, strict=True)
    syntax, receiver, operands = expected
    (site,) = [site for site in graph.call_sites.values() if site.syntax == syntax]
    assert (site.receiver.expression if site.receiver else None) == receiver
    assert tuple((arg.kind, arg.name, arg.expression) for arg in site.arguments) == operands
    assert "argument_syntax_unavailable" not in site.gaps
    assert "call_prefix_unavailable" not in site.gaps
    for operand in (*site.arguments, *((site.receiver,) if site.receiver else ())):
        assert _source_at(path.read_bytes(), operand.location) == operand.expression.encode()
    if language == "powershell":
        assert "parameter_mapping_unverified" in site.gaps


@pytest.mark.parametrize(("language", "extension", "source"), _SMOKES)
def test_runtime_frontends_retain_and_summarize_explicit_claims(
    tmp_path: Path, language: str, extension: str, source: str
) -> None:
    path = tmp_path / f"app.{extension}"
    path.write_text(source)
    graph = parse_file(str(path), language, strict=True)
    target = next(
        unit
        for unit in graph.nodes.values()
        if unit.id in {"app:target", "app:App.target", "app:Target"}
    )
    (site,) = [
        site
        for site in graph.call_sites.values()
        if site.arguments and site.arguments[0].expression == "9"
    ]
    engine = QueryEngine.from_graph(graph)
    claim = ConstraintPredicate(ArgumentRef(0), "equals", (ConstraintLiteral("integer", 9),))
    engine.annotate_constraint(
        site.caller_id,
        site.id,
        claim,
        semantics=f"{language}:reviewed-value",
        evidence=(ConstraintEvidence(site.location, site.source_sha256),),
        reviewed=True,
    )
    (saved,) = engine.constraints_of(site.caller_id)
    assert saved["active"]
    if not target.parameters:
        # Bash has implicit positional inputs; do not invent a formal signature.
        assert language == "bash"
        with pytest.raises(ValueError, match="parameter"):
            engine.constraint_summary(target.id, 0)
        return
    summary = engine.constraint_summary(
        target.id,
        0,
        assumptions=("complete_callers", f"argument_mapping:{site.id}:0=0"),
    )
    assert summary["status"] == "conditional"
    assert summary["predicate"]["values"] == ({"sort": "integer", "value": 9},)


@pytest.mark.parametrize("expression", ["left + right", "label += 9", "(left,right) = (7,9)"])
def test_julia_expressions_are_not_relabelled_as_keywords(tmp_path: Path, expression: str) -> None:
    path = tmp_path / "app.jl"
    path.write_text(f"caller() = target({expression})\n")
    graph = parse_file(str(path), "julia", strict=True)
    (site,) = [site for site in graph.call_sites.values() if site.syntax.startswith("target(")]
    (argument,) = site.arguments
    assert (argument.kind, argument.name, argument.expression) == ("positional", None, expression)


@pytest.mark.parametrize("values", [(), ("7",), ("7", "9")])
def test_dafny_parenthesized_calls_keep_exact_operand_counts(
    tmp_path: Path, values: tuple[str, ...]
) -> None:
    parameters = ", ".join(f"x{index}:int" for index in range(len(values)))
    call = "Target(" + ", ".join(values) + ")"
    path = tmp_path / "app.dfy"
    path.write_text(f"method Target({parameters}) {{}} method Caller() {{ {call}; }}")
    graph = parse_file(str(path), "dafny")
    (site,) = graph.call_sites.values()
    assert site.syntax == call
    assert tuple(argument.expression for argument in site.arguments) == values
    assert all(argument.kind == "positional" for argument in site.arguments)
    assert site.gaps == ()
