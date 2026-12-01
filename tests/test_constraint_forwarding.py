"""Explicit wrapper claims preserve scope, depth, routes and cache ancestry."""

from __future__ import annotations

import json
from dataclasses import FrozenInstanceError, replace
from pathlib import Path

import pytest

from tests.parse_work import count_work
from trailmark.analysis.constraint_entailment import entails, satisfiable
from trailmark.models import (
    ArgumentRef,
    CallSite,
    ConstraintBoolean,
    ConstraintEvidence,
    ConstraintExpr,
    ConstraintLiteral,
    ConstraintPredicate,
    ConstraintSlice,
    ParameterForward,
    ParameterRef,
)
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def test_shared_wrappers_have_bounded_work_and_output(tmp_path: Path) -> None:
    work = []
    for size in (6, 24):
        engine = _chain(tmp_path / str(size), size, repeated=True)
        result, steps = count_work(
            lambda engine=engine, size=size: engine.constraint_summary(
                "target", 0, assumptions=_assumptions(size), max_depth=32
            ),
            max_work=800_000,
        )
        assert result["status"] == "conditional" and result["gaps"] == ()
        assert len(json.dumps(result)) < 20_000
        work.append(steps)
    assert work[1] <= 6 * work[0]


def _facts() -> ConstraintBoolean:
    return ConstraintBoolean(
        "and",
        (
            ConstraintPredicate(
                ArgumentRef(0), "prefix", (ConstraintLiteral("text", "safe"),), "codepoints"
            ),
            ConstraintPredicate(
                ArgumentRef(0), "length", (ConstraintLiteral("integer", 4),), "codepoints"
            ),
        ),
    )


def _save(engine: QueryEngine, site: CallSite, predicate: ConstraintExpr) -> None:
    assert engine.annotate_constraint(
        site.caller_id,
        site.id,
        predicate,
        semantics="python:text",
        reviewed=True,
        evidence=(ConstraintEvidence(site.location, site.source_sha256),),
    )


def _chain(root: Path, count: int, *, repeated: bool = False) -> QueryEngine:
    root.mkdir()
    source = ["def target(value): return value\n"]
    previous = "target"
    for index in range(count):
        source.append(f"def w{index}(value):\n    {previous}(value)\n")
        if repeated:
            source.append(f"    {previous}(value)\n")
        previous = f"w{index}"
    source.append(f"def entry(value): return {previous}(value)\n")
    (root / "app.py").write_text("".join(source))
    engine = QueryEngine.from_directory(str(root))
    for site in engine._store._graph.call_sites.values():
        predicate = (
            _facts() if site.caller_id == "app:entry" else ParameterForward(ArgumentRef(0), 0)
        )
        _save(engine, site, predicate)
    return engine


def _assumptions(count: int) -> tuple[str, ...]:
    return ("complete_callers", *(f"complete_callers:app:w{index}" for index in range(count)))


def _query() -> ConstraintPredicate:
    return ConstraintPredicate(
        ParameterRef(0), "prefix", (ConstraintLiteral("text", "safe"),), "codepoints"
    )


def test_each_upstream_wrapper_needs_scoped_completeness(tmp_path: Path) -> None:
    engine = _chain(tmp_path / "app", 2)
    incomplete = engine.constraint_summary("target", 0, assumptions=("complete_callers",))
    assert incomplete["status"] == "unknown"
    assert "caller_completeness_unverified" in incomplete["gaps"]
    assert "forwarded_summary_unknown" in incomplete["gaps"]
    assert incomplete["unblock"] == ("complete_callers:app:w0", "complete_callers:app:w1")
    assumptions = ("complete_callers", *incomplete["unblock"])
    complete = engine.constraint_summary("target", 0, assumptions=assumptions)
    assert complete["status"] == "conditional" and complete["gaps"] == complete["unblock"] == ()
    assert (
        engine.constraint_entails("target", 0, _query(), assumptions=assumptions)["result"] == "yes"
    )
    scoped_root = tuple(name for name in assumptions if name != "complete_callers") + (
        "complete_callers:app:target",
    )
    assert (
        engine.constraint_entails("target", 0, _query(), assumptions=scoped_root)["result"] == "yes"
    )
    receipt = complete["sites"][0]["forwarded"][0]
    assert receipt["node_id"] == "app:w0" and receipt["parameter"] == 0
    assert receipt["status"] == "conditional" and receipt["gaps"] == ()
    assert receipt["semantics"] == ("python:text",) and receipt["assumptions"] == assumptions
    assert receipt["call_site_ids"] and receipt["unblock"] == ()
    assert "sites" not in receipt
    restored = QueryEngine.from_snapshot(engine.to_snapshot())
    assert restored.constraint_summary("target", 0, assumptions=assumptions) == complete
    claim = restored._store.annotations_for("app:w0")[0].constraint
    assert claim is not None and isinstance(claim.predicate, ParameterForward)


@pytest.mark.parametrize(
    ("wrappers", "depth", "conditional"),
    [
        (0, 0, True),
        (1, 0, False),
        (1, 1, True),
        (8, 8, True),
        (9, 8, False),
        (9, 9, True),
        (32, 32, True),
        (33, 32, False),
    ],
)
def test_forwarding_depth_is_enforced_on_all_query_surfaces(
    tmp_path: Path, wrappers: int, depth: int, conditional: bool
) -> None:
    engine = _chain(tmp_path / "app", wrappers)
    assumptions = _assumptions(wrappers)
    summary = engine.constraint_summary("target", 0, assumptions=assumptions, max_depth=depth)
    assert (summary["status"] == "conditional") is conditional
    assert ("forwarding_depth_exceeded" in summary["gaps"]) is not conditional
    result = engine.constraint_entails(
        "target", 0, _query(), assumptions=assumptions, max_depth=depth
    )
    assert result["result"] == ("yes" if conditional else "unknown")
    engine.annotate_precondition("target", 0, _query(), semantics="python:text")
    check = engine.check_preconditions("target", assumptions=assumptions, max_depth=depth)[0]
    assert check["status"] == ("yes" if conditional else "unknown")


@pytest.mark.parametrize("depth", [-1, 33, True, 1.5])
def test_summary_rejects_invalid_depths(tmp_path: Path, depth: int) -> None:
    engine = _chain(tmp_path / "app", 0)
    with pytest.raises(ValueError, match="integer from 0 through 32"):
        engine.constraint_summary("target", 0, max_depth=depth)


@pytest.mark.parametrize(
    ("argument", "parameter"),
    [
        (ArgumentRef(None, receiver=True), 0),
        (ArgumentRef(0, slices=(ConstraintSlice(0, 1, "bytes"),)), 0),
        (ArgumentRef(0), -1),
        (ArgumentRef(0), True),
    ],
)
def test_forwarding_requires_a_whole_operand_and_caller_index(
    argument: ArgumentRef, parameter: int
) -> None:
    with pytest.raises(ValueError):
        ParameterForward(argument, parameter)


def test_unknown_caller_parameter_is_rejected_and_stale_indices_are_retained(
    tmp_path: Path,
) -> None:
    engine = _chain(tmp_path / "app", 1)
    site = engine._store.call_sites("app:w0")[0]
    with pytest.raises(ValueError, match="forwarding caller parameter"):
        _save(engine, site, ParameterForward(ArgumentRef(0), 1))
    graph = engine._store._graph
    caller = graph.nodes["app:w0"]
    graph.nodes[caller.id] = replace(caller, parameters=())
    graph.parameter_bindings[caller.id] = ()
    state = engine.constraints_of("w0")[0]
    assert not state["active"] and state["stale_reasons"] == ("signature_changed",)
    assert QueryEngine.from_snapshot(engine.to_snapshot()).constraints_of("w0") == [state]


def test_forwarding_is_not_a_standalone_parameter_fact() -> None:
    forward = ParameterForward(ArgumentRef(0), 0)
    assert entails(forward, _query()) == "unknown"
    assert satisfiable(forward) == "unknown"
    with pytest.raises(FrozenInstanceError):
        forward.parameter = 1  # ty: ignore[invalid-assignment]
