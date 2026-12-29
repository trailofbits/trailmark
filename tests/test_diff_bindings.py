"""Signature profile changes on shared graph nodes must survive snapshot comparison."""

from dataclasses import replace
from pathlib import Path

import pytest

from trailmark.analysis.diff import format_diff
from trailmark.models import (
    ArgumentRef,
    ConstraintEvidence,
    ConstraintLiteral,
    ConstraintPredicate,
    ParameterRef,
)
from trailmark.parse import parse_directory
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _slot(name: str, *, positional: bool = False, preserving: bool = True) -> dict[str, object]:
    return {
        "name": name,
        "kind": "positional_only" if positional else "positional_or_keyword",
        "value_preserving": preserving,
    }


def _check_change(
    before: QueryEngine,
    after: QueryEngine,
    old: list[dict[str, object]] | None,
    new: list[dict[str, object]] | None,
) -> None:
    for earlier, later, left, right in ((before, after, old, new), (after, before, new, old)):
        diff = later.diff_against(earlier)
        assert diff["nodes"] == {
            "added": [],
            "removed": [],
            "modified": [
                {
                    "id": "app:target",
                    "changes": {"parameter_bindings": {"before": left, "after": right}},
                }
            ],
        }
        assert diff["summary_delta"] == {}
        assert diff["edges"] == diff["call_sites"] == {"added": [], "removed": []}
        assert "  ~ app:target  (parameter_bindings)" in format_diff(diff)


def test_positional_separator_changes_one_binding_without_changing_call_syntax(
    tmp_path: Path,
) -> None:
    def snapshot(name: str, parameters: str) -> QueryEngine:
        root = tmp_path / name
        root.mkdir()
        (root / "app.py").write_text(
            f"def target({parameters}): return z\n"
            "def steady(z, a): return a\n"
            "def caller(): return target(z=7, a=9)\n"
        )
        engine = QueryEngine.from_directory(str(root), language="python", strict=True)
        return QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)

    before = snapshot("before", "z, a")
    after = snapshot("after", "z, /, a")
    _check_change(
        before, after, [_slot("z"), _slot("a")], [_slot("z", positional=True), _slot("a")]
    )
    assert after.diff_against(before)["annotations"] == {"added": [], "removed": []}
    assert format_diff(after.diff_against(snapshot("clone", "z, /, a"))) == "No structural changes."


@pytest.mark.parametrize("parameter", ["", "x"])
def test_profile_absence_is_distinct_from_known_slots(tmp_path: Path, parameter: str) -> None:
    (tmp_path / "app.py").write_text(f"def target({parameter}): pass\ndef steady(): pass\n")
    graph = parse_directory(str(tmp_path), "python", strict=True)
    engine = QueryEngine.from_graph(graph)
    known = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    del graph.parameter_bindings["app:target"]
    absent = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    _check_change(known, absent, [_slot(parameter)] if parameter else [], None)


def test_conversion_change_reports_binding_and_stale_claim_and_requirement(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text(
        "def target(x, y): return x\n"
        "def steady(x, y): return y\n"
        "def caller(): return target(7, 9)\n"
    )
    graph = parse_directory(str(tmp_path), "python", strict=True)
    engine = QueryEngine.from_graph(graph)
    (site,) = graph.call_sites.values()
    values = (ConstraintLiteral("integer", 7),)
    assert engine.annotate_constraint(
        site.caller_id,
        site.id,
        ConstraintPredicate(ArgumentRef(0), "equals", values),
        semantics="integers",
        evidence=(ConstraintEvidence(site.arguments[0].location, site.source_sha256),),
    )
    assert engine.annotate_precondition(
        "app:target",
        0,
        ConstraintPredicate(ParameterRef(0), "equals", values),
        semantics="integers",
    )
    before = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    first, second = graph.parameter_bindings["app:target"]
    graph.parameter_bindings["app:target"] = (replace(first, value_preserving=False), second)
    after = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    _check_change(
        before, after, [_slot("x"), _slot("y")], [_slot("x", preserving=False), _slot("y")]
    )
    annotations = after.diff_against(before)["annotations"]
    assert before.diff_against(after)["annotations"] == {
        "added": annotations["removed"],
        "removed": annotations["added"],
    }
    for action, stale in (("removed", False), ("added", True)):
        records = annotations[action]
        assert sorted(row["node"]["name"] for row in records) == ["caller", "target"]
        by_owner = {row["node"]["name"]: row for row in records}
        assert by_owner["target"]["requirement"]["stale"] is stale
        claim = by_owner["caller"]["constraint"]
        assert claim["active"] is (not stale)
        assert claim["stale_reasons"] == (("signature_changed",) if stale else ())
