"""Traversal results remain valid across depth budgets, ordering and cyclic ancestors."""

from __future__ import annotations

import inspect
from dataclasses import FrozenInstanceError, replace
from pathlib import Path

import pytest

from tests.test_constraint_forwarding import _assumptions, _chain, _facts, _query, _save
from trailmark.analysis import _constraint_forwarding as traversal
from trailmark.models import (
    ArgumentRef,
    ConstraintBoolean,
    ConstraintLiteral,
    ConstraintPredicate,
    ConstraintSlice,
    ForwardedSummary,
    ParameterForward,
    ParameterRef,
)
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _build(root: Path, source: str) -> QueryEngine:
    root.mkdir()
    (root / "app.py").write_text(source)
    engine = QueryEngine.from_directory(str(root))
    for site in engine._store._graph.call_sites.values():
        _save(
            engine,
            site,
            _facts() if site.caller_id == "app:entry" else ParameterForward(ArgumentRef(0), 0),
        )
    return engine


def _scoped(*names: str) -> tuple[str, ...]:
    return ("complete_callers", *(f"complete_callers:app:{name}" for name in names))


@pytest.mark.parametrize("reverse", [False, True])
def test_unequal_depth_diamond_is_independent_of_traversal_order(
    tmp_path: Path, reverse: bool
) -> None:
    short, long = ("z_short", "a_long") if reverse else ("a_short", "z_long")
    engine = _build(
        tmp_path / "app",
        "def target(value): return value\n"
        f"def {short}(value): target(value)\ndef {long}(value): target(value)\n"
        f"def mid(value): {long}(value)\ndef shared(value):\n    {short}(value)\n    mid(value)\n"
        "def upstream(value): shared(value)\ndef entry(value): upstream(value)\n",
    )
    assumptions = _scoped(short, long, "mid", "shared", "upstream")
    limited = engine.constraint_entails("target", 0, _query(), assumptions=assumptions, max_depth=3)
    assert limited["result"] == "unknown" and "forwarding_depth_exceeded" in limited["gaps"]
    assert {site["caller_id"]: site["result"] for site in limited["sites"]} == {
        f"app:{short}": "yes",
        f"app:{long}": "unknown",
    }
    complete = engine.constraint_entails(
        "target", 0, _query(), assumptions=assumptions, max_depth=4
    )
    assert complete["result"] == "yes" and complete["gaps"] == ()


@pytest.mark.parametrize("reverse", [False, True])
def test_cycle_with_an_independent_route_retains_both_ancestry_outcomes(
    tmp_path: Path, reverse: bool
) -> None:
    left, right = ("z_left", "a_right") if reverse else ("a_left", "z_right")
    engine = _build(
        tmp_path / "app",
        "def target(value): return value\n"
        f"def {left}(value):\n    target(value)\n    shared(value)\n"
        f"def {right}(value): target(value)\ndef shared(value):\n"
        f"    {left}(value)\n    {right}(value)\n"
        "def entry(value): shared(value)\n",
    )
    assumptions = _scoped(left, right, "shared")
    result = engine.constraint_summary("target", 0, assumptions=assumptions, max_depth=3)
    assert result["status"] == "unknown"
    assert {"forwarding_cycle", "forwarding_depth_exceeded", "forwarded_summary_unknown"} <= set(
        result["gaps"]
    )
    inside = engine.constraint_summary("shared", 0, assumptions=assumptions)
    assert inside["status"] == "unknown" and "forwarding_cycle" in inside["gaps"]
    sites = {site["caller_id"]: site for site in inside["sites"]}
    assert sites["app:entry"]["status"] == "conditional"
    assert sites["app:entry"]["gaps"] == ()


def test_repeated_cyclic_requests_reuse_a_valid_equal_ancestry_cache_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _build(
        tmp_path / "app",
        "def target(value): b(value)\n"
        "def a(value):\n    target(value)\n    b(value)\n"
        "def b(value):\n    a(value)\n    a(value)\n",
    )
    original = traversal._make_frame
    created = []

    def record(context: traversal._Context, task: traversal._Task) -> traversal._Frame:
        created.append(task.state)
        return original(context, task)

    monkeypatch.setattr(traversal, "_make_frame", record)
    result = engine.constraint_summary("target", 0, assumptions=_scoped("a", "b"))
    assert result["status"] == "unknown" and "forwarding_cycle" in result["gaps"]
    assert created == [("app:target", 0), ("app:a", 0), ("app:b", 0)]


def test_forwarded_parameter_indices_and_slices_are_retargeted(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text(
        "def target(value): return value\n"
        "def wrapper(unrelated, value): target(value)\ndef entry(value): wrapper(0, value)\n"
    )
    engine = QueryEngine.from_directory(str(tmp_path))
    _save(engine, engine._store.call_sites("app:wrapper")[0], ParameterForward(ArgumentRef(0), 1))
    sliced = (ConstraintSlice(1, None, "codepoints"),)
    _save(
        engine,
        engine._store.call_sites("app:entry")[0],
        ConstraintPredicate(
            ArgumentRef(1, slices=sliced),
            "prefix",
            (ConstraintLiteral("text", "af"),),
            "codepoints",
        ),
    )
    query = ConstraintPredicate(
        ParameterRef(0, slices=sliced), "prefix", (ConstraintLiteral("text", "af"),), "codepoints"
    )
    result = engine.constraint_entails("target", 0, query, assumptions=_scoped("wrapper"))
    assert result["result"] == "yes" and result["gaps"] == ()
    receipt = result["sites"][0]["forwarded"][0]
    assert receipt["parameter"] == receipt["predicate"]["subject"]["parameter"] == 1
    assert result["sites"][0]["predicate"]["subject"]["parameter"] == 0
    assert (
        result["sites"][0]["predicate"]["subject"]["slices"]
        == receipt["predicate"]["subject"]["slices"]
    )


def test_negating_a_forwarding_relation_does_not_negate_upstream_facts(tmp_path: Path) -> None:
    engine = _chain(tmp_path / "app", 1)
    engine.clear_annotations("w0")
    _save(
        engine,
        engine._store.call_sites("app:w0")[0],
        ConstraintBoolean("not", (ParameterForward(ArgumentRef(0), 0),)),
    )
    result = engine.constraint_entails("target", 0, _query(), assumptions=_assumptions(1))
    assert result["result"] == "unknown"
    assert "forwarded_summary_unknown" in result["gaps"]
    assert result["sites"][0]["forwarded"] == ()


def test_independent_local_facts_survive_unknown_forwarding(tmp_path: Path) -> None:
    engine = _chain(tmp_path / "app", 1)
    _save(engine, engine._store.call_sites("app:w0")[0], _facts())
    result = engine.constraint_entails("target", 0, _query(), assumptions=("complete_callers",))
    assert result["result"] == "yes" and result["summary_status"] == "conditional"
    assert {"caller_completeness_unverified", "forwarded_summary_unknown"} <= set(result["gaps"])
    assert result["sites"][0]["unblock"] == ("complete_callers:app:w0",)


def test_unknown_negated_relation_cannot_remove_an_incoming_alternative(tmp_path: Path) -> None:
    engine = _chain(tmp_path / "app", 1)
    engine.clear_annotations("w0")
    predicate = ConstraintBoolean(
        "or",
        (
            ConstraintBoolean("not", (ParameterForward(ArgumentRef(0), 0),)),
            ConstraintPredicate(
                ArgumentRef(0), "prefix", (ConstraintLiteral("text", "safe"),), "codepoints"
            ),
        ),
    )
    _save(engine, engine._store.call_sites("app:w0")[0], predicate)
    result = engine.constraint_entails("target", 0, _query(), assumptions=_assumptions(1))
    assert result["result"] == "unknown"
    assert "unsatisfiable_incoming_constraint" not in result["gaps"]


def test_forwarding_never_translates_semantics_profiles(tmp_path: Path) -> None:
    engine = _chain(tmp_path / "app", 1)
    graph = engine._store._graph
    annotation = graph.annotations["app:entry"][0]
    assert annotation.constraint is not None
    graph.annotations["app:entry"][0] = replace(
        annotation, constraint=replace(annotation.constraint, semantics="different:text")
    )
    result = engine.constraint_entails("target", 0, _query(), assumptions=_assumptions(1))
    assert result["result"] == "unknown"
    assert "conflicting_semantics_profiles" in result["gaps"]
    assert result["sites"][0]["result"] == "unknown"
    assert "conflicting_semantics_profiles" in result["sites"][0]["gaps"]


def test_root_completeness_covers_other_parameters_of_the_same_declaration(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text(
        "def target(first, second): target(second, first)\ndef entry(value): target(value, value)\n"
    )
    engine = QueryEngine.from_directory(str(tmp_path))
    recursive = engine._store.call_sites("app:target")[0]
    _save(engine, recursive, ParameterForward(ArgumentRef(0), 1))
    _save(engine, recursive, ParameterForward(ArgumentRef(1), 0))
    entry = engine._store.call_sites("app:entry")[0]
    for parameter in (0, 1):
        _save(
            engine,
            entry,
            ConstraintPredicate(
                ArgumentRef(parameter), "prefix", (ConstraintLiteral("text", "safe"),), "codepoints"
            ),
        )
    result = engine.constraint_summary("target", 0, assumptions=("complete_callers",))
    assert result["status"] == "unknown" and "forwarding_cycle" in result["gaps"]
    assert "caller_completeness_unverified" not in result["gaps"]
    assert result["unblock"] == ()


def test_traversal_records_and_public_receipts_preserve_immutable_context(tmp_path: Path) -> None:
    engine = _chain(tmp_path / "app", 1)
    context = traversal._context(engine._store._graph, "app:target", 0, _assumptions(1))
    task = traversal._Task(("app:target", 0), 8, frozenset(), {}, None)
    frame = traversal._make_frame(context, task)
    summary = engine._store.constraint_summary("app:target", 0, assumptions=_assumptions(1))
    assert summary is not None
    receipt = summary.sites[0].forwarded[0]
    assert isinstance(receipt, ForwardedSummary)
    result = traversal._Result(summary, frozenset({task.state}), frozenset())
    for value, attribute in (
        (context, "root"),
        (context.indexes, "incoming"),
        (task, "remaining"),
        (frame, "task"),
        (frame.requests[0], "forward"),
        (result, "blocked_by"),
        (receipt, "status"),
    ):
        with pytest.raises(FrozenInstanceError):
            setattr(value, attribute, None)
    for name in ("assumptions", "semantics", "call_site_ids", "unblock"):
        assert (
            inspect.signature(ForwardedSummary).parameters[name].kind
            == inspect.Parameter.KEYWORD_ONLY
        )
