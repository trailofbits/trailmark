"""Portable claim files preserve attribution, exact attachment and inactive review hints."""

from __future__ import annotations

import inspect
import json
from copy import deepcopy
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from typing import Any

import pytest

from tests.parse_work import count_work
from trailmark.analysis.constraint_claims import claims_to_dict, read_claims
from trailmark.models import (
    AnnotationKind,
    ArgumentRef,
    ClaimEvidence,
    ClaimImportReport,
    ClaimProvenance,
    ClaimRecord,
    ClaimSiteHint,
    ConstraintClaim,
    ConstraintClaims,
    ConstraintEvidence,
    ConstraintLiteral,
    ConstraintPredicate,
    EdgeConfidence,
    OrphanedClaim,
    PortableClaim,
    StaleClaim,
    TypeRef,
)
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine
from trailmark.source_policy import SourcePolicy, SourceRoot

pytestmark = pytest.mark.mutation_fast


def test_cyclic_claim_input_has_bounded_work() -> None:
    cyclic: list = []
    cyclic.append(cyclic)
    with pytest.raises(ValueError, match="JSON nesting exceeds 512"):
        count_work(lambda: read_claims(cyclic), max_work=20_000)


def _engine(root: Path, *, save: bool = True) -> QueryEngine:
    root.mkdir(parents=True, exist_ok=True)
    (root / "app.py").write_text(
        "def target(value): return value\ndef caller(value): return target(value)\n"
        "def noise(value): return other(value)\ndef other(value): return value\n"
    )
    (root / "guard.py").write_text("def guard(value): return True\n")
    (root / "unrelated.py").write_text("def unrelated(): return 1\n")
    engine = QueryEngine.from_directory(str(root))
    if save:
        _save(engine)
    return engine


def _save(engine: QueryEngine) -> None:
    caller = engine._store.find_node_id("caller")
    assert caller is not None
    graph = engine._store._graph
    site = engine._store.call_sites(caller)[0]
    evidence = next(unit.location for unit in graph.nodes.values() if unit.name == "guard")
    assert engine.annotate_constraint(
        caller,
        site.id,
        ConstraintPredicate(ArgumentRef(0), "equals", (ConstraintLiteral("text", "safe"),)),
        semantics="python:text",
        reviewed=True,
        source="llm",
        description="Reviewed guard",
        evidence=(ConstraintEvidence(evidence, graph.source_digests[evidence.file_path]),),
    )


def test_relocated_checkout_and_unrelated_edits_preserve_active_claims(tmp_path: Path) -> None:
    original = _engine(tmp_path / "before")
    records = original.export_claims()
    assert records.keys() == {"format", "claims_version", "grammar_version", "claims"}
    assert records["format"] == "trailmark.constraint_claims"
    assert records["claims_version"] == records["grammar_version"] == 1
    assert str(tmp_path) not in json.dumps(records)
    assert records["claims"][0]["claim"]["evidence"][0]["source_key"] == ["root", "guard.py"]
    assert records["claims"][0]["site"] == {
        "caller": "app:caller",
        "source_key": ["root", "app.py"],
        "line": 2,
        "syntax": "target(value)",
        "callees": ["app:target"],
        "operands": ["value"],
    }
    destination = tmp_path / "after"
    _engine(destination, save=False)
    (destination / "unrelated.py").write_text("def unrelated(): return 42\n")
    imported = QueryEngine.from_directory(str(destination))
    assert imported.import_claims(json.loads(json.dumps(records))) == {
        "imported": 1,
        "duplicates": 0,
        "stale": [],
        "orphaned": [],
    }
    state = imported.constraints_of("caller")[0]
    assert state["active"] and state["stale_reasons"] == ()
    claim = state["constraint"]
    assert claim["justification"] == "asserted"
    assert claim["provenance"] == ({"source": "llm", "justification": "reviewed"},)
    assert state["source"] == "llm" and state["description"] == "Reviewed guard"
    assert claim["dependencies"] == records["claims"][0]["claim"]["dependencies"]
    assert claim["evidence"][0]["location"]["file_path"] == str(destination / "guard.py")
    assert (
        imported.constraint_summary("target", 0, assumptions=("complete_callers",))["status"]
        == "unknown"
    )
    assert (
        imported.constraint_summary(
            "target", 0, assumptions=("complete_callers", "accept_asserted_constraints")
        )["status"]
        == "conditional"
    )
    assert QueryEngine.from_snapshot(imported.to_snapshot()).constraints_of("caller") == [state]


def test_reimport_is_idempotent_within_and_between_artifacts(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    packet = engine.export_claims()
    assert engine.import_claims(packet)["duplicates"] == 1
    engine.clear_annotations("caller")
    doubled = deepcopy(packet)
    doubled["claims"] *= 2
    assert engine.import_claims(doubled) == {
        "imported": 1,
        "duplicates": 1,
        "stale": [],
        "orphaned": [],
    }
    assert engine.import_claims(packet)["duplicates"] == 1
    exported = engine.export_claims()
    assert engine.import_claims(exported)["duplicates"] == 1
    assert len(engine.constraints_of("caller")) == 1
    assert packet["claims"][0]["claim"]["justification"] == "reviewed"


def _named_engine(root: Path, *, save: bool) -> QueryEngine:
    app, dep = root / "app", root / "dep"
    app.mkdir(parents=True)
    dep.mkdir()
    (app / "same.py").write_text(
        "def target(value): return value\ndef caller(value): return target(value)\n"
    )
    (dep / "same.py").write_text("def guard(value): return True\n")
    engine = QueryEngine.from_directory(
        str(app),
        source_policy=SourcePolicy(
            (
                SourceRoot(str(app), "app"),
                SourceRoot(str(dep), "dep", "dependency"),
            )
        ),
    )
    if save:
        _save(engine)
    return engine


def test_named_roots_resolve_evidence_files_without_call_sites(tmp_path: Path) -> None:
    original = _named_engine(tmp_path / "first", save=True)
    packet = original.export_claims()
    record = packet["claims"][0]
    assert record["caller"] == "app::same:caller"
    assert record["site"]["source_key"] == ["app", "same.py"]
    assert record["claim"]["evidence"][0]["source_key"] == ["dep", "same.py"]
    assert not any(site["source_key"][0] == "dep" for site in original.call_sites("caller"))
    imported = _named_engine(tmp_path / "second", save=False)
    assert imported.import_claims(packet)["imported"] == 1
    state = imported.constraints_of("caller")[0]
    assert state["active"]
    assert state["constraint"]["evidence"][0]["location"]["file_path"] == str(
        tmp_path / "second/dep/same.py"
    )
    assert imported.export_claims()["claims"][0]["site"] == record["site"]


@pytest.mark.parametrize("change", ["missing", "changed", "signature", "binding", "syntax"])
def test_stale_exact_site_claims_remain_inactive_and_idempotent(
    tmp_path: Path, change: str
) -> None:
    engine = _engine(tmp_path)
    packet = engine.export_claims()
    engine.clear_annotations("caller")
    graph = engine._store._graph
    reasons = _change_receipts(engine, change)
    engine._store.rebuild_index()
    result = engine.import_claims(packet)
    assert result["imported"] == 1 and result["duplicates"] == 0 and result["orphaned"] == []
    assert len(result["stale"]) == 1
    assert result["stale"][0]["stale_reasons"] == [reasons]
    state = engine.constraints_of("caller")[0]
    assert not state["active"] and state["stale_reasons"] == (reasons,)
    assert engine.import_claims(packet)["duplicates"] == 1
    assert QueryEngine.from_snapshot(engine.to_snapshot()).constraints_of("caller") == [state]
    assert len(graph.annotations["app:caller"]) == 1


def _change_receipts(engine: QueryEngine, change: str) -> str:
    graph = engine._store._graph
    path = str(Path(graph.root_path) / "guard.py")
    if change == "missing":
        graph.source_digests.pop(path)
        return "evidence_file_missing"
    if change == "changed":
        graph.source_digests[path] = "0" * 64
        return "evidence_file_changed"
    if change == "signature":
        target = graph.nodes["app:target"]
        graph.nodes[target.id] = replace(
            target, parameters=(replace(target.parameters[0], type_ref=TypeRef("str")),)
        )
        return "signature_changed"
    if change == "binding":
        graph.edges = [replace(edge, confidence=EdgeConfidence.UNCERTAIN) for edge in graph.edges]
        return "binding_changed"
    site = engine._store.call_sites("app:caller")[0]
    graph.call_sites[site.id] = replace(site, syntax="target(changed)")
    return "call_site_changed"


def test_orphan_candidates_are_bounded_and_never_attached(tmp_path: Path) -> None:
    _engine(tmp_path, save=False)
    path = tmp_path / "app.py"
    source = "def target(value): return value\ndef caller(value):\n" + "    target(value)\n" * 8
    path.write_text(source)
    original = QueryEngine.from_directory(str(tmp_path))
    _save(original)
    packet = original.export_claims()
    path.write_text("\n\n" + source)
    moved = QueryEngine.from_directory(str(tmp_path))
    result = moved.import_claims(packet)
    assert result["imported"] == result["duplicates"] == 0 and result["stale"] == []
    orphan = result["orphaned"][0]
    assert orphan["record"] == packet["claims"][0]
    assert len(orphan["candidates"]) == 5
    assert {candidate["caller_id"] for candidate in orphan["candidates"]} == {"app:caller"}
    sites = {site["id"]: site for site in moved.call_sites("caller")}
    for candidate in orphan["candidates"]:
        assert candidate["id"] in sites
        assert candidate["location"] == sites[candidate["id"]]["location"]
    snapshot_text = moved.to_snapshot()
    snapshot = json.loads(snapshot_text)
    assert all("id" not in site for site in snapshot["graph"]["call_sites"].values())
    assert QueryEngine.from_snapshot(snapshot_text).call_sites("caller") == moved.call_sites(
        "caller"
    )
    assert moved.constraints_of("caller") == []
    assert (
        moved.constraint_summary("target", 0, assumptions=("complete_callers",))["status"]
        == "unknown"
    )
    packet["claims"][0]["site"].update(callees=["absent"], operands=["different"])
    assert moved.import_claims(packet)["orphaned"][0]["candidates"] == []


def test_invalid_later_record_cannot_partially_import_an_artifact(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    packet = engine.export_claims()
    engine.clear_annotations("caller")
    invalid = deepcopy(packet["claims"][0])
    invalid["caller"] = invalid["site"]["caller"] = "app:target"
    packet["claims"].append(invalid)
    with pytest.raises(ValueError, match="annotation owner"):
        engine.import_claims(packet)
    assert engine.constraints_of("caller") == engine.constraints_of("target") == []


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("format", "other"),
        ("claims_version", 2),
        ("claims_version", True),
        ("grammar_version", 2),
        ("grammar_version", True),
        ("trailmark_version", "9.0.0"),
    ],
)
def test_artifact_has_its_own_strict_version(tmp_path: Path, field: str, value: Any) -> None:
    engine = _engine(tmp_path)
    packet = engine.export_claims()
    packet[field] = value
    with pytest.raises(ValueError):
        engine.import_claims(packet)


@pytest.mark.parametrize(
    "key", [["absent", "guard.py"], ["root", "../guard.py"], ["root", "/guard.py"]]
)
def test_unknown_roots_and_traversal_are_rejected(tmp_path: Path, key: list[str]) -> None:
    engine = _engine(tmp_path)
    packet = engine.export_claims()
    engine.clear_annotations("caller")
    packet["claims"][0]["claim"]["evidence"][0]["source_key"] = key
    with pytest.raises(ValueError):
        engine.import_claims(packet)
    assert engine.constraints_of("caller") == []


@pytest.mark.parametrize("field", ["site", "evidence"])
def test_orphaned_records_with_unknown_roots_cannot_partially_import(
    tmp_path: Path, field: str
) -> None:
    engine = _engine(tmp_path)
    packet = engine.export_claims()
    engine.clear_annotations("caller")
    invalid = deepcopy(packet["claims"][0])
    invalid["claim"]["call_site_id"] = "call:" + "a" * 24
    selected = invalid["site"] if field == "site" else invalid["claim"]["evidence"][0]
    selected["source_key"][0] = "absent"
    packet["claims"].append(invalid)
    with pytest.raises(ValueError, match="Unknown claim evidence root"):
        engine.import_claims(packet)
    assert engine.constraints_of("caller") == []


def test_invalid_subjects_are_rejected_even_for_orphaned_records(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    packet = engine.export_claims()
    claim = packet["claims"][0]["claim"]
    claim["call_site_id"] = "call:" + "a" * 24
    claim["predicate"]["subject"] = {"parameter": 0, "slices": []}
    with pytest.raises(ValueError, match="observed operand"):
        engine.import_claims(packet)


def test_graph_and_store_return_models_and_empty_artifacts(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    model = engine._store.export_claims()
    assert isinstance(model, ConstraintClaims) and isinstance(model.claims[0], ClaimRecord)
    assert engine._store._graph.export_claims() == model
    engine.clear_annotations("caller")
    assert engine._store._graph.import_claims(model) == ClaimImportReport(1, 0, (), ())
    assert engine._store.import_claims(model) == ClaimImportReport(0, 1, (), ())
    assert claims_to_dict(model)["claims"][0]["claim"]["justification"] == "reviewed"
    assert engine.export_claims()["claims"][0]["claim"]["justification"] == "asserted"
    assert read_claims(claims_to_dict(model)) == model
    engine.clear_annotations("caller")
    engine.annotate("caller", AnnotationKind.AUDIT_NOTE, "No claim")
    empty = engine.export_claims()
    assert empty["claims"] == []
    assert engine.import_claims(empty) == {
        "imported": 0,
        "duplicates": 0,
        "stale": [],
        "orphaned": [],
    }


def test_single_file_graphs_resolve_sources_from_their_receipts(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    graph = parse_file(str(tmp_path / "app.py"))
    graph.root_path = ""
    local = QueryEngine.from_graph(graph)
    annotation = engine._store.annotations_for("app:caller")[0]
    assert annotation.constraint is not None
    site = local._store.call_sites("app:caller")[0]
    claim = replace(
        annotation.constraint, evidence=(ConstraintEvidence(site.location, site.source_sha256),)
    )
    local._store.add_annotation("app:caller", replace(annotation, constraint=claim))
    packet = local.export_claims()
    local.clear_annotations("caller")
    assert local.import_claims(packet)["imported"] == 1


def test_portable_models_are_frozen_and_keep_optional_fields_keyword_only(tmp_path: Path) -> None:
    model = _engine(tmp_path)._store.export_claims()
    record = model.claims[0]
    assert replace(record.site, line=1).line == 1
    values = [
        model,
        record,
        record.claim,
        record.site,
        record.claim.evidence[0],
        ClaimProvenance("llm", "reviewed"),
        StaleClaim(record, ("signature_changed",)),
        OrphanedClaim(record, ()),
        ClaimImportReport(0, 0, (), ()),
    ]
    for value in values:
        field = next(iter(value.__dataclass_fields__))
        with pytest.raises(FrozenInstanceError):
            setattr(value, field, None)
    for cls, names in (
        (ConstraintClaim, ("provenance",)),
        (ClaimEvidence, ("start_col", "end_col")),
        (ClaimSiteHint, ("callees", "operands")),
        (PortableClaim, ("assumptions", "justification", "grammar_version", "provenance")),
        (ConstraintClaims, ("format", "claims_version", "grammar_version")),
    ):
        assert all(
            inspect.signature(cls).parameters[name].kind == inspect.Parameter.KEYWORD_ONLY
            for name in names
        )


@pytest.mark.parametrize(
    ("kind", "changes"),
    [
        ("evidence", {"source_key": ("root", "../guard.py")}),
        ("evidence", {"start_line": 0}),
        ("evidence", {"end_line": 0}),
        ("evidence", {"start_col": -1}),
        ("evidence", {"source_sha256": "bad"}),
        ("hint", {"caller": ""}),
        ("hint", {"caller": None}),
        ("hint", {"line": 0}),
        ("hint", {"line": True}),
        ("record", {"source": ""}),
        ("record", {"source": None}),
        ("record", {"caller": "other"}),
        ("artifact", {"format": "other"}),
        ("artifact", {"claims_version": 2}),
        ("artifact", {"claims_version": True}),
        ("artifact", {"grammar_version": 2}),
        ("artifact", {"grammar_version": True}),
        ("artifact", {"claims": []}),
        ("artifact", {"claims": ("untyped",)}),
        ("payload", {"evidence": []}),
        ("payload", {"evidence": ("untyped",)}),
        ("payload", {"provenance": []}),
        ("payload", {"provenance": ("untyped",)}),
        ("provenance", {"source": ""}),
        ("provenance", {"source": None}),
        ("provenance", {"justification": "verified"}),
    ],
)
def test_portable_model_constructors_reject_invalid_records(
    tmp_path: Path, kind: str, changes: dict[str, Any]
) -> None:
    model = _engine(tmp_path)._store.export_claims()
    record = model.claims[0]
    values = {
        "artifact": model,
        "record": record,
        "payload": record.claim,
        "hint": record.site,
        "evidence": record.claim.evidence[0],
        "provenance": ClaimProvenance("llm", "reviewed"),
    }
    with pytest.raises(ValueError):
        replace(values[kind], **changes)


def test_nonempty_portable_evidence_lists_are_rejected(tmp_path: Path) -> None:
    claim = _engine(tmp_path)._store.export_claims().claims[0].claim
    with pytest.raises(ValueError, match="immutable typed tuple"):
        replace(claim, evidence=list(claim.evidence))


def test_attribution_remains_distinct_and_provenance_does_not_repeat(tmp_path: Path) -> None:
    first = _engine(tmp_path / "first")
    packet = first.export_claims()
    second = _engine(tmp_path / "second", save=False)
    second.import_claims(packet)
    third = _engine(tmp_path / "third", save=False)
    third.import_claims(second.export_claims())
    fourth = _engine(tmp_path / "fourth", save=False)
    fourth.import_claims(third.export_claims())
    history = third.constraints_of("caller")[0]["constraint"]["provenance"]
    assert history == (
        {"source": "llm", "justification": "reviewed"},
        {"source": "llm", "justification": "asserted"},
    )
    assert fourth.constraints_of("caller")[0]["constraint"]["provenance"] == history
    packet["claims"][0]["source"] = "manual"
    assert fourth.import_claims(packet)["imported"] == 1
    assert {item["source"] for item in fourth.constraints_of("caller")} == {"llm", "manual"}


def test_export_of_a_missing_call_retains_only_available_owner_hints(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    graph = engine._store._graph
    graph.call_sites.pop(engine._store.call_sites("app:caller")[0].id)
    packet = engine.export_claims()
    hint = packet["claims"][0]["site"]
    assert hint == {
        "caller": "app:caller",
        "source_key": ["root", "app.py"],
        "line": 2,
        "syntax": "",
        "callees": [],
        "operands": [],
    }
    engine.clear_annotations("caller")
    assert engine.import_claims(packet)["orphaned"][0]["candidates"] == []
    assert engine.constraints_of("caller") == []


def test_conflicting_site_or_evidence_ownership_cannot_attach_a_claim(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    packet = engine.export_claims()
    engine.clear_annotations("caller")
    wrong_site = deepcopy(packet)
    wrong_site["claims"][0]["site"]["source_key"] = ["root", "different.py"]
    with pytest.raises(ValueError, match="source key"):
        engine.import_claims(wrong_site)
    graph = engine._store._graph
    graph.source_policy = {
        "roots": [{"name": "root", "path": str(tmp_path)}, {"name": "dep", "path": str(tmp_path)}],
        "files": [{"root": "dep", "path": str(tmp_path / "guard.py")}],
    }
    with pytest.raises(ValueError, match="ownership"):
        engine.import_claims(packet)
    assert engine.constraints_of("caller") == []


@pytest.mark.parametrize(("depth", "exceeded"), [(511, False), (512, True)])
def test_wire_nesting_limit_has_a_bounded_diagnostic(depth: int, exceeded: bool) -> None:
    nested: Any = 0
    for _ in range(depth):
        nested = [nested]
    packet = {"unknown": nested}
    with pytest.raises(ValueError) as caught:
        read_claims(packet)
    assert ("JSON nesting exceeds 512" in str(caught.value)) is exceeded
    cyclic: list = []
    cyclic.append(cyclic)
    with pytest.raises(ValueError, match="JSON nesting exceeds 512"):
        read_claims(cyclic)


def _merged_engine(root: Path) -> tuple[QueryEngine, tuple[Path, ...]]:
    graphs = []
    evidence_files = []
    for name in ("app", "library", "guards"):
        directory = root / name
        directory.mkdir(parents=True)
        path = directory / "same.py"
        path.write_text(
            "def target(value): return value\ndef caller(value): return target(value)\n"
            if name == "app"
            else "VALUE = 1\n"
        )
        graphs.append(
            parse_directory(
                str(directory), source_policy=SourcePolicy((SourceRoot(str(directory), name),))
            )
        )
        if name != "app":
            evidence_files.append(path)
    graphs[1].merge(graphs[2])
    graphs[0].merge(graphs[1])
    return QueryEngine.from_graph(graphs[0]), tuple(evidence_files)


def test_merged_claims_survive_snapshots_and_import_into_relocated_components(
    tmp_path: Path,
) -> None:
    from trailmark.models import SourceLocation

    original, files = _merged_engine(tmp_path / "before")
    graph = original._store._graph
    site = original.call_sites("caller")[0]
    assert original.annotate_constraint(
        "caller",
        site["id"],
        ConstraintPredicate(ArgumentRef(0), "equals", (ConstraintLiteral("text", "safe"),)),
        semantics="python:text",
        reviewed=True,
        evidence=tuple(
            ConstraintEvidence(SourceLocation(str(path), 1, 1), graph.source_digests[str(path)])
            for path in files
        ),
    )
    assert not any(site.location.file_path in map(str, files) for site in graph.call_sites.values())
    loaded = QueryEngine.from_snapshot(original.to_snapshot(), verify_sources=True)
    packet = loaded.export_claims()
    assert [item["source_key"] for item in packet["claims"][0]["claim"]["evidence"]] == [
        ["library", "same.py"],
        ["guards", "same.py"],
    ]
    assert packet["claims"][0]["site"]["source_key"] == ["app", "same.py"]
    destination, relocated = _merged_engine(tmp_path / "after")
    assert destination.import_claims(packet) == {
        "imported": 1,
        "duplicates": 0,
        "stale": [],
        "orphaned": [],
    }
    state = destination.constraints_of("caller")[0]
    assert state["active"]
    assert [item["location"]["file_path"] for item in state["constraint"]["evidence"]] == list(
        map(str, relocated)
    )
    assert destination.export_claims()["claims"][0]["site"] == packet["claims"][0]["site"]


def test_many_claims_index_source_paths_once_per_import_and_export(tmp_path: Path) -> None:
    from trailmark.models import SourceLocation

    work = []
    for count in (100, 400):
        engine = _engine(tmp_path / str(count), save=False)
        graph = engine._store._graph
        site = engine.call_sites("caller")[0]
        paths = [str(Path(graph.root_path) / f"evidence{index}.py") for index in range(count)]
        graph.source_digests.update(dict.fromkeys(paths, "a" * 64))
        graph.source_policy["files"] = [
            {"root": "root", "path": path} for path in graph.source_digests
        ]
        for index, path in enumerate(paths):
            assert engine.annotate_constraint(
                "caller",
                site["id"],
                ConstraintPredicate(
                    ArgumentRef(0), "equals", (ConstraintLiteral("integer", index),)
                ),
                semantics="reviewed:integers",
                evidence=(ConstraintEvidence(SourceLocation(path, 1, 1), "a" * 64),),
            )
        packet, export_work = count_work(engine.export_claims, max_work=2_000_000)
        assert len(packet["claims"]) == count
        engine.clear_annotations("caller")
        report, import_work = count_work(
            lambda engine=engine, packet=packet: engine.import_claims(packet), max_work=2_000_000
        )
        assert report == {"imported": count, "duplicates": 0, "stale": [], "orphaned": []}
        work.append((export_work, import_work))
    assert 0 < work[1][0] <= 5 * work[0][0]
    assert 0 < work[1][1] <= 5 * work[0][1]
