"""Claims retain local evidence and explain stale source, binding and signature facts."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from trailmark.analysis.constraint_freshness import relocation_candidates
from trailmark.models import (
    ArgumentRef,
    CodeGraph,
    ConstraintEvidence,
    ConstraintLiteral,
    ConstraintPredicate,
    EdgeConfidence,
    EdgeKind,
    TypeRef,
)
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _engine(root: Path) -> QueryEngine:
    root.mkdir(exist_ok=True)
    (root / "app.py").write_text(
        "def target(value): return value\ndef caller(value): return target(value)\n"
    )
    supporting = root / "support.py"
    supporting.write_text("def guard(value): return True\n")
    (root / "unrelated.py").write_text("def unrelated(): return 1\n")
    engine = QueryEngine.from_directory(str(root))
    graph = engine._store._graph
    site = engine._store.call_sites("app:caller")[0]
    engine.annotate_constraint(
        "caller",
        site.id,
        ConstraintPredicate(ArgumentRef(0), "equals", (ConstraintLiteral("text", "safe"),)),
        semantics="python:text",
        reviewed=True,
        evidence=(
            ConstraintEvidence(
                graph.nodes["support:guard"].location, graph.source_digests[str(supporting)]
            ),
        ),
    )
    return engine


def _remove_site(engine: QueryEngine) -> None:
    site = engine._store.call_sites("app:caller")[0]
    engine._store._graph.call_sites.pop(site.id)


def _change_site(engine: QueryEngine) -> None:
    site = engine._store.call_sites("app:caller")[0]
    engine._store._graph.call_sites[site.id] = replace(site, syntax="target(changed)")


def _change_binding(engine: QueryEngine) -> None:
    graph = engine._store._graph
    graph.edges = [
        replace(edge, confidence=EdgeConfidence.INFERRED) if edge.kind == EdgeKind.CALLS else edge
        for edge in graph.edges
    ]


def _change_signature(engine: QueryEngine) -> None:
    graph = engine._store._graph
    target = graph.nodes["app:target"]
    parameter = replace(target.parameters[0], type_ref=TypeRef("str"))
    graph.nodes[target.id] = replace(target, parameters=(parameter,))


def _remove_evidence(engine: QueryEngine) -> None:
    graph = engine._store._graph
    graph.source_digests.pop(str(Path(graph.root_path) / "support.py"))


def _change_evidence(engine: QueryEngine) -> None:
    graph = engine._store._graph
    path = Path(graph.root_path) / "support.py"
    path.write_text("def guard(value): return False\n")
    graph.source_digests[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (_remove_site, "call_site_missing"),
        (_change_site, "call_site_changed"),
        (_change_binding, "binding_changed"),
        (_change_signature, "signature_changed"),
        (_remove_evidence, "evidence_file_missing"),
        (_change_evidence, "evidence_file_changed"),
    ],
)
def test_each_dependency_change_has_a_specific_stale_reason(
    tmp_path: Path, change: Callable[[QueryEngine], None], reason: str
) -> None:
    engine = _engine(tmp_path)
    change(engine)
    engine._store.rebuild_index()
    state = engine.constraints_of("caller")[0]
    assert not state["active"]
    assert state["stale_reasons"] == (reason,)
    restored = QueryEngine.from_snapshot(engine.to_snapshot())
    assert restored.constraints_of("caller")[0] == state


def test_unrelated_file_edit_preserves_a_claim_in_a_fresh_parse(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    annotation = engine._store.annotations_for("app:caller")[0]
    (tmp_path / "unrelated.py").write_text("def unrelated(): return 2\n")
    reparsed = QueryEngine.from_directory(str(tmp_path))
    assert reparsed._store.add_annotation("app:caller", annotation)
    state = reparsed.constraints_of("caller")[0]
    assert state["active"]
    assert state["stale_reasons"] == ()
    result = reparsed.constraint_summary("target", 0, assumptions=("complete_callers",))
    assert result["status"] == "conditional"


def test_dependency_digests_do_not_depend_on_checkout_paths(tmp_path: Path) -> None:
    first = _engine(tmp_path / "first")
    second = _engine(tmp_path / "second")
    left = first.constraints_of("caller")[0]["constraint"]["dependencies"]
    right = second.constraints_of("caller")[0]["constraint"]["dependencies"]
    assert left == right


@pytest.mark.parametrize("execution", ["deferred", "unknown"])
def test_historical_claim_survives_a_change_in_execution_evidence(
    tmp_path: Path, execution: str
) -> None:
    engine = _engine(tmp_path)
    graph = engine._store._graph
    site = engine._store.call_sites("app:caller")[0]
    graph.call_sites[site.id] = replace(site, execution=execution)
    restored = QueryEngine.from_snapshot(engine.to_snapshot())
    state = restored.constraints_of("caller")[0]
    assert not state["active"]
    assert state["stale_reasons"] == ("call_site_changed",)


def test_relocation_uses_the_source_scope_without_checkout_module_prefixes(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    site = engine._store.call_sites("app:caller")[0]
    candidates = relocation_candidates(
        engine._store._graph,
        caller_id="old_checkout:caller",
        source_key=site.source_key,
        callees=("old_checkout:target",),
    )
    assert tuple(candidate.id for candidate in candidates) == (site.id,)


def test_canonical_dependency_digests_have_a_persistence_vector(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    assert engine.constraints_of("caller")[0]["constraint"]["dependencies"] == {
        "call_site": "14c8c8ecfe943c980a4c6fc0f35b1170837ad463675ce3bcc0654538f6e174e1",
        "bindings": "745ec0f51b5496c8309f794fb40843cc78797eaec2830e0f79bb40d211e314e6",
        "signatures": "ae03559c6ab947f19f13a0746ff804e9f96af10efa21d5115fafdbaa6a8e773c",
    }


@pytest.mark.parametrize("depth", [128, 129])
@pytest.mark.parametrize("declaration", ["app:target", "app:caller"])
def test_signature_hashing_bounds_untrusted_type_nesting(
    tmp_path: Path, depth: int, declaration: str
) -> None:
    engine = _engine(tmp_path)
    graph = engine._store._graph
    target = graph.nodes[declaration]
    reference = TypeRef("str")
    for _ in range(depth):
        reference = TypeRef("list", generic_args=(reference,))
    parameter = replace(target.parameters[0], type_ref=reference)
    graph.nodes[target.id] = replace(target, parameters=(parameter,))
    site = engine._store.call_sites("app:caller")[0]
    if depth == 128:
        assert engine._store.constraint_dependencies(site.id)
    else:
        with pytest.raises(ValueError, match="signature nesting exceeds 128"):
            engine._store.constraint_dependencies(site.id)


def test_an_unknown_binding_profile_differs_from_a_known_empty_profile(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("def target(): pass\ndef caller(): target()\n")
    engine = QueryEngine.from_directory(str(tmp_path))
    site = engine._store.call_sites("app:caller")[0]
    known = engine._store.constraint_dependencies(site.id)
    assert engine._store._graph.parameter_bindings.pop("app:target") == ()
    unknown = engine._store.constraint_dependencies(site.id)
    assert unknown.signatures != known.signatures


def test_rebuilding_the_edge_index_discards_removed_bindings(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    site = engine._store.call_sites("app:caller")[0]
    graph = engine._store._graph
    original = engine._store.call_site_edges(site.id)
    assert len(original) == 1
    graph.edges.append(replace(original[0], kind=EdgeKind.REFERENCES))
    engine._store.rebuild_index()
    assert engine._store.call_site_edges(site.id) == original
    graph.edges = [edge for edge in graph.edges if edge.kind != EdgeKind.CALLS]
    engine._store.rebuild_index()
    assert engine._store.call_site_edges(site.id) == []
    assert "binding_changed" in engine.constraints_of("caller")[0]["stale_reasons"]


def test_unknown_sites_have_no_edges_or_dependency_factory_result(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    assert engine._store.call_site_edges("missing") == []
    with pytest.raises(ValueError, match="call site"):
        engine._store.constraint_dependencies("missing")


def test_relocation_requires_matching_owner_file_and_some_evidence(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text(
        "def target(value): pass\ndef other(value): pass\n"
        "def caller(value):\n target(value)\n target(other)\n other(value)\n other(other)\n"
        "def distract(value): target(value)\n"
    )
    (tmp_path / "elsewhere.py").write_text("def caller(value): target(value)\n")
    engine = QueryEngine.from_directory(str(tmp_path))
    sites = engine._store.call_sites("app:caller")
    candidates = relocation_candidates(
        engine._store._graph,
        caller_id="root::app:caller",
        source_key=sites[0].source_key,
        callees=("app:target",),
        operands=("value",),
    )
    assert {site.syntax for site in candidates} == {
        "target(value)",
        "target(other)",
        "other(value)",
    }
    assert all(site.caller_id == "app:caller" for site in candidates)
    assert (
        relocation_candidates(
            engine._store._graph, caller_id="app:caller", source_key=sites[0].source_key
        )
        == ()
    )


def test_relocation_keeps_at_most_five_nearest_candidates(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text(
        "def target(value): pass\ndef caller(value):\n" + " target(value)\n" * 8
    )
    engine = QueryEngine.from_directory(str(tmp_path))
    site = engine._store.call_sites("app:caller")[0]
    candidates = relocation_candidates(
        engine._store._graph,
        caller_id="app:caller",
        source_key=site.source_key,
        callees=("app:target",),
        line=7,
    )
    assert len(candidates) == 5
    assert {site.location.start_line for site in candidates} == {5, 6, 7, 8, 9}


def test_qualified_callers_are_not_collapsed_to_their_leaf_name(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    site = engine._store.call_sites("app:caller")[0]
    left = replace(site, caller_id="mod:Left::run")
    right = replace(site, caller_id="mod:Right::run")
    graph = CodeGraph(call_sites={left.id: left, right.id: right})
    assert relocation_candidates(
        graph, caller_id=left.caller_id, source_key=left.source_key, operands=("value",)
    ) == (left,)
