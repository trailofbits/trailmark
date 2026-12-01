"""Readable constraints retain subjects, Boolean grouping and explicit units."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.parse_work import count_work
from trailmark.models import (
    ArgumentRef,
    ConstraintBoolean,
    ConstraintEvidence,
    ConstraintLiteral,
    ConstraintPredicate,
    ConstraintSlice,
    ParameterForward,
    ParameterRef,
)
from trailmark.models.constraints import ConstraintOperation, ConstraintSort, ConstraintUnit
from trailmark.query.api import QueryEngine
from trailmark.query.constraint_render import _join, _RenderLimitError, render_constraint

pytestmark = pytest.mark.mutation_fast


def test_forwarding_distinguishes_the_call_operand_from_the_callers_parameter() -> None:
    assert render_constraint(ParameterForward(ArgumentRef(1), 0)) == "arg[1] ← caller.p[0]"


@pytest.mark.parametrize("separator", ["", ",", " ∧ "])
@pytest.mark.parametrize("count", [1, 2, 3])
def test_join_budget_includes_exactly_the_inserted_separators(separator: str, count: int) -> None:
    parts = ["x"] * (count - 1)
    parts.append("y" * (131_072 - (count - 1) * (1 + len(separator))))
    assert _join(parts, separator) == separator.join(parts)
    parts[-1] += "z"
    with pytest.raises(_RenderLimitError):
        _join(parts, separator)


@pytest.mark.parametrize(
    ("sort", "value", "expected"),
    [
        ("text", 'a"\\\n☃', '"a\\"\\\\\\n☃"'),
        ("bytes", "001f2021225c7e7f80ff", 'b"\\x00\\x1f !\\x22\\x5c~\\x7f\\x80\\xff"'),
        ("integer", -12, "-12"),
        ("real", 1.25, "1.25"),
        ("boolean", True, "true"),
        ("boolean", False, "false"),
        ("null", None, "null"),
    ],
)
def test_literals_do_not_confuse_bytes_text_or_scalar_sorts(
    sort: ConstraintSort, value: str | int | float | bool | None, expected: str
) -> None:
    expression = ConstraintPredicate(ArgumentRef(0), "equals", (ConstraintLiteral(sort, value),))
    assert render_constraint(expression) == f"arg[0] == {expected}"


@pytest.mark.parametrize(
    ("operation", "values", "unit", "expected"),
    [
        ("type", (ConstraintLiteral("text", "text"),), None, 'type(p[2], "text")'),
        (
            "one_of",
            (ConstraintLiteral("integer", 1), ConstraintLiteral("integer", 3)),
            None,
            "p[2] ∈ {1, 3}",
        ),
        (
            "range",
            (ConstraintLiteral("integer", -3), ConstraintLiteral("integer", 8)),
            None,
            "p[2] ∈ [-3, 8]",
        ),
        ("length", (ConstraintLiteral("integer", 35),), "bytes", "len(p[2]) == 35 bytes"),
        (
            "length",
            (ConstraintLiteral("integer", 1), ConstraintLiteral("integer", 9)),
            "elements",
            "len(p[2]) ∈ [1, 9] elements",
        ),
        (
            "prefix",
            (ConstraintLiteral("text", "v1:"),),
            "codepoints",
            'prefix(p[2], "v1:") codepoints',
        ),
        ("suffix", (ConstraintLiteral("bytes", "00"),), "bytes", 'suffix(p[2], b"\\x00") bytes'),
        (
            "contains",
            (ConstraintLiteral("bytes", "0d0a"),),
            "bytes",
            'contains(p[2], b"\\x0d\\x0a") bytes',
        ),
    ],
)
def test_operations_keep_units_and_inclusive_bounds(
    operation: ConstraintOperation,
    values: tuple[ConstraintLiteral, ...],
    unit: ConstraintUnit | None,
    expected: str,
) -> None:
    assert (
        render_constraint(ConstraintPredicate(ParameterRef(2), operation, values, unit)) == expected
    )


@pytest.mark.parametrize("as_bytes", [False, True])
@pytest.mark.parametrize(
    ("characters", "name"),
    [
        ("0123456789", "digits"),
        ("abcdef0123456789", "hex_lower"),
        ("ABCDEF0123456789", "hex_upper"),
        ("0123456789abcdefABCDEF", "hex"),
        ("".join(chr(value) for value in range(128)), "ascii"),
    ],
)
def test_named_charsets_do_not_depend_on_source_order(
    characters: str, name: str, as_bytes: bool
) -> None:
    literal = (
        ConstraintLiteral("bytes", characters.encode().hex())
        if as_bytes
        else ConstraintLiteral("text", characters)
    )
    expression = ConstraintPredicate(
        ArgumentRef(receiver=True), "charset", (literal,), "bytes" if as_bytes else "codepoints"
    )
    assert render_constraint(expression) == f"receiver ⊆ {name} {expression.unit}"


def test_custom_charset_slices_and_boolean_grouping() -> None:
    subject = ParameterRef(0, (ConstraintSlice(3, 9, "bytes"), ConstraintSlice(0, None, "bytes")))
    atom = ConstraintPredicate(subject, "charset", (ConstraintLiteral("bytes", "4142"),), "bytes")
    negated = ConstraintBoolean("not", (atom,))
    alternative = ConstraintBoolean("or", (negated, ConstraintBoolean("false")))
    expression = ConstraintBoolean("and", (ConstraintBoolean("true"), alternative))
    assert (
        render_constraint(expression)
        == '(true ∧ (¬(p[0][3:9] bytes[0:] bytes ⊆ b"AB" bytes) ∨ false))'
    )


def test_renderer_limits_depth_work_and_output_without_hiding_the_typed_predicate() -> None:
    expression = ConstraintBoolean("true")
    for _ in range(128):
        expression = ConstraintBoolean("not", (expression,))
    assert render_constraint(expression) == "¬(" * 128 + "true" + ")" * 128
    marker = "… (rendering limit exceeded)"
    assert render_constraint(ConstraintBoolean("not", (expression,))) == marker
    terms = (ConstraintBoolean("true"),) * 16_383
    assert (
        render_constraint(ConstraintBoolean("and", terms))
        == "(" + " ∧ ".join(["true"] * 16_383) + ")"
    )
    assert render_constraint(ConstraintBoolean("and", (*terms, terms[0]))) == marker
    size = 131_072 - len('arg[0] == ""')
    atom = ConstraintPredicate(ArgumentRef(0), "equals", (ConstraintLiteral("text", "x" * size),))
    assert len(render_constraint(atom)) == 131_072
    larger = ConstraintPredicate(
        ArgumentRef(0), "equals", (ConstraintLiteral("text", "x" * (size + 1)),)
    )
    assert render_constraint(larger) == marker
    cyclic = ConstraintBoolean("not", (ConstraintBoolean("true"),))
    object.__setattr__(cyclic, "terms", (cyclic,))
    result, _ = count_work(lambda: render_constraint(cyclic), max_work=20_000)
    assert result == marker


def test_query_claim_and_summary_rendering_preserves_snapshot_payloads(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("def target(v): return v\ndef caller(v): return target(v)\n")
    engine = QueryEngine.from_directory(str(tmp_path))
    site = engine._store.call_sites("app:caller")[0]
    predicate = ConstraintPredicate(ArgumentRef(0), "equals", (ConstraintLiteral("text", "safe"),))
    engine.annotate_constraint(
        "caller",
        site.id,
        predicate,
        semantics="text",
        evidence=(ConstraintEvidence(site.location, site.source_sha256),),
        reviewed=True,
    )
    snapshot = engine.to_snapshot()
    claim = engine.constraints_of("caller")[0]
    assert claim["rendered"] == 'arg[0] == "safe"'
    assert claim["constraint"]["predicate"]["subject"]["index"] == 0
    summary = engine.constraint_summary("target", 0, assumptions=("complete_callers",))
    assert summary["rendered"] == 'p[0] == "safe"'
    assert engine.to_snapshot() == snapshot
    assert QueryEngine.from_snapshot(snapshot).constraints_of("caller") == [claim]
