"""Derived predicates have explicit bounds even when wrapper paths share subgraphs."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.parse_work import count_work
from tests.test_constraint_forwarding import _assumptions, _chain, _query, _save
from trailmark.analysis._constraint_sites import _predicate_limit
from trailmark.models import (
    ArgumentRef,
    ConstraintBoolean,
    ConstraintExpr,
    ConstraintLiteral,
    ConstraintPredicate,
)

pytestmark = pytest.mark.mutation_fast


def _length(upper: int) -> ConstraintPredicate:
    return ConstraintPredicate(
        ArgumentRef(0),
        "length",
        (ConstraintLiteral("integer", 0), ConstraintLiteral("integer", upper)),
        "codepoints",
    )


def test_distinct_guards_on_shared_routes_cannot_expand_without_a_bound(tmp_path: Path) -> None:
    engine = _chain(tmp_path / "app", 14, repeated=True)
    for index, site in enumerate(engine._store._graph.call_sites.values()):
        if site.caller_id != "app:entry":
            _save(engine, site, _length(1000 + index))
    result, work = count_work(
        lambda: engine.constraint_summary("target", 0, assumptions=_assumptions(14), max_depth=32),
        max_work=20_000_000,
    )
    assert "summary_size_exceeded" in result["gaps"]
    assert work > 0
    decision = engine.constraint_entails(
        "target", 0, _query(), assumptions=_assumptions(14), max_depth=32
    )
    assert decision["result"] == "unknown"


@pytest.mark.parametrize(("terms", "expected"), [(16_383, None), (16_384, "summary_size_exceeded")])
def test_derived_predicate_node_limit_counts_the_composition_node(
    terms: int, expected: str | None
) -> None:
    expression = ConstraintBoolean("and", tuple(_length(upper) for upper in range(1, terms + 1)))
    assert _predicate_limit(expression) == expected


@pytest.mark.parametrize("additional_fact", [False, True])
def test_forwarding_retains_depth_128_and_rejects_a_derived_level_129(
    tmp_path: Path, additional_fact: bool
) -> None:
    engine = _chain(tmp_path / "app", 1)
    expression: ConstraintExpr = ConstraintPredicate(
        ArgumentRef(0), "prefix", (ConstraintLiteral("text", "safe"),), "codepoints"
    )
    for _ in range(128):
        expression = ConstraintBoolean("not", (expression,))
    engine.clear_annotations("entry")
    _save(engine, engine._store.call_sites("app:entry")[0], expression)
    if additional_fact:
        _save(engine, engine._store.call_sites("app:w0")[0], _length(1000))
    result = engine.constraint_summary("target", 0, assumptions=_assumptions(1))
    assert ("summary_nesting_exceeded" in result["gaps"]) is additional_fact
    assert result["status"] == ("unknown" if additional_fact else "conditional")
