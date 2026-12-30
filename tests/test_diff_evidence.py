"""Evidence diffs preserve occurrence attachment and ignore checkout paths and positions."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest

from tests.parse_work import count_work
from trailmark.analysis._diff_evidence import _multiset, _value, diff_evidence
from trailmark.analysis.diff import _type_summary, compute_diff, format_diff
from trailmark.models import (
    Annotation,
    AnnotationKind,
    ArgumentRef,
    ClaimProvenance,
    CodeEdge,
    CodeGraph,
    CodeUnit,
    ConstraintBoolean,
    ConstraintEvidence,
    ConstraintLiteral,
    ConstraintPredicate,
    EdgeConfidence,
    EdgeKind,
    NodeKind,
    NodeOrigin,
    Parameter,
    ParameterRef,
    ParseDiagnostic,
    SourceLocation,
    TypeRef,
)
from trailmark.models.entrypoints import EntrypointEvidence
from trailmark.query.api import QueryEngine
from trailmark.source_policy import SourcePolicy, SourceRoot

pytestmark = pytest.mark.mutation_fast


# Keep this bounded-work test first: a broken post-order flag can loop in later tests.
def test_evidence_encoding_uses_linear_bounded_work() -> None:
    work = []
    for count in (100, 400):
        encoded, visits = count_work(
            lambda count=count: _value(tuple(range(count))), max_work=100_000
        )
        assert encoded == list(range(count))
        assert visits > 0
        work.append(visits)
    assert work[1] <= 5 * work[0]


def test_recorded_source_paths_are_indexed_once_per_evidence_comparison() -> None:
    work = []
    for count in (100, 400):
        graph = CodeGraph(root_path="/source")
        graph.source_policy = {
            "roots": [{"name": "root", "path": "/source"}],
            "files": [
                {"root": "root", "path": f"/source/file{index}.py"} for index in range(count)
            ],
        }
        graph.nodes = {
            f"file{index}:run": CodeUnit(
                f"file{index}:run",
                "run",
                NodeKind.FUNCTION,
                SourceLocation(f"/source/file{index}.py", 1, 1),
            )
            for index in range(count)
        }
        result, visits = count_work(
            lambda graph=graph: diff_evidence(CodeGraph(), graph), max_work=1_000_000
        )
        assert result["call_sites"] == {"added": [], "removed": []}
        assert visits > 0
        work.append(visits)
    assert work[1] <= 6 * work[0]


@pytest.mark.parametrize(("calls", "prefix"), [(1, ""), (2, "\n\n")])
@pytest.mark.parametrize(
    ("kind", "origin"),
    [
        (NodeKind.PROXY, NodeOrigin.PROXY),
        (NodeKind.PROXY, NodeOrigin.SOURCE),
        (NodeKind.FUNCTION, NodeOrigin.PROXY),
    ],
)
def test_earlier_external_callers_do_not_change_existing_call_evidence(
    tmp_path: Path, calls: int, prefix: str, kind: NodeKind, origin: NodeOrigin
) -> None:
    graphs = []
    source = "import os\ndef run():\n" + "    os.getcwd()\n" * calls
    for checkout in ("before", "after"):
        root = tmp_path / checkout
        root.mkdir()
        (root / "b.py").write_text((prefix if checkout == "after" else "") + source)
        if checkout == "after":
            (root / "a.py").write_text("import os\ndef run(): return os.getcwd()\n")
        graph = QueryEngine.from_directory(str(root))._store._graph
        proxy_id = "proxy.unresolved:os.getcwd"
        # Public graph records may identify a placeholder through either field.
        graph.nodes[proxy_id] = replace(graph.nodes[proxy_id], kind=kind, origin=origin)
        graphs.append(graph)
    changes = diff_evidence(*graphs)["call_sites"]
    assert changes["removed"] == []
    assert len(changes["added"]) == 1
    assert changes["added"][0]["caller"]["source"]["relative"] == "a.py"


def test_external_call_evidence_is_portable_across_checkouts_and_line_moves(tmp_path: Path) -> None:
    graphs = []
    for checkout, prefix in (("before", ""), ("after", "\n\n")):
        root = tmp_path / checkout
        root.mkdir()
        (root / "b.py").write_text(prefix + "import os\ndef run(): return os.getcwd()\n")
        graphs.append(QueryEngine.from_directory(str(root))._store._graph)
    assert diff_evidence(*graphs)["call_sites"] == {"added": [], "removed": []}


def test_earlier_external_callers_preserve_named_root_proxy_bindings(tmp_path: Path) -> None:
    graphs = []
    for checkout in ("before", "after"):
        roots = []
        for name in ("app", "dep"):
            root = tmp_path / checkout / name
            root.mkdir(parents=True)
            (root / "b.py").write_text("import os\ndef run(): return os.getcwd()\n")
            if checkout == "after" and name == "app":
                (root / "a.py").write_text("import os\ndef run(): return os.getcwd()\n")
            roots.append(SourceRoot(str(root), name))
        graphs.append(
            QueryEngine.from_directory(
                roots[0].path, source_policy=SourcePolicy(tuple(roots))
            )._store._graph
        )
    changes = diff_evidence(*graphs)["call_sites"]
    assert changes["removed"] == []
    assert len(changes["added"]) == 1
    added = changes["added"][0]
    assert added["caller"]["source"] == {"root": "app", "relative": "a.py"}
    assert added["bindings"][0]["target"]["proxy"] == "app::proxy.unresolved:os.getcwd"


def test_changed_external_import_binding_remains_visible_with_identical_call_syntax(
    tmp_path: Path,
) -> None:
    graphs = []
    for checkout, target in (("before", "getcwd"), ("after", "getpid")):
        root = tmp_path / checkout
        root.mkdir()
        (root / "app.py").write_text(
            f"from os import {target} as external\ndef run(): return external()\n"
        )
        graphs.append(QueryEngine.from_directory(str(root))._store._graph)
    changes = diff_evidence(*graphs)["call_sites"]
    assert len(changes["added"]) == len(changes["removed"]) == 1
    assert changes["added"][0]["syntax"] == changes["removed"][0]["syntax"] == "external()"
    assert changes["added"][0]["bindings"][0]["target"]["name"] == "os.getpid"
    assert changes["removed"][0]["bindings"][0]["target"]["name"] == "os.getcwd"


@pytest.mark.parametrize(
    ("old_id", "new_id"),
    [
        ("proxy.unresolved:external", "proxy.external:external"),
        ("proxy.unresolved:a_.c:external", "proxy.unresolved:b_.c:external"),
        ("proxy.unresolved:file@7_.c:external", "proxy.unresolved:file@8_.c:external"),
        ("app::proxy.unresolved:external", "dep::proxy.unresolved:external"),
    ],
)
def test_proxy_bindings_retain_category_module_and_named_root_scope(
    tmp_path: Path, old_id: str, new_id: str
) -> None:
    before = _engine(tmp_path / "source", calls=1)._store._graph
    site = next(iter(before.call_sites.values()))
    proxy = CodeUnit(
        old_id,
        "external",
        NodeKind.PROXY,
        site.location,
        origin=NodeOrigin.PROXY,
        attributes=(("raw_symbol", "external"),),
    )
    before.nodes[old_id] = proxy
    before.edges = [
        replace(edge, target_id=old_id) if edge.location == site.location else edge
        for edge in before.edges
    ]
    after = deepcopy(before)
    after.nodes.pop(old_id)
    after.nodes[new_id] = replace(proxy, id=new_id)
    after.edges = [
        replace(edge, target_id=new_id) if edge.location == site.location else edge
        for edge in after.edges
    ]
    changes = diff_evidence(before, after)["call_sites"]
    assert len(changes["added"]) == len(changes["removed"]) == 1
    assert changes["added"][0]["bindings"] != changes["removed"][0]["bindings"]


def test_c_family_external_targets_keep_their_module_scope(tmp_path: Path) -> None:
    for name in ("a.c", "b.c"):
        (tmp_path / name).write_text("int caller(void) { return missing(); }\n")
    graph = QueryEngine.from_directory(str(tmp_path), language="c")._store._graph
    calls = diff_evidence(CodeGraph(), graph)["call_sites"]["added"]
    assert len(calls) == 2
    assert {call["bindings"][0]["target"]["proxy"] for call in calls} == {
        "proxy.unresolved:a_.c:missing",
        "proxy.unresolved:b_.c:missing",
    }


def test_imported_producer_attribution_remains_visible_in_evidence_diffs(tmp_path: Path) -> None:
    before, after = _engine(tmp_path / "before", calls=1), _engine(tmp_path / "after", calls=1)
    for engine in (before, after):
        _claims(engine, ("safe",))
    graph = after._store._graph
    annotation = graph.annotations["app:caller"][0]
    assert annotation.constraint is not None
    graph.annotations["app:caller"] = [
        replace(
            annotation,
            constraint=replace(
                annotation.constraint, provenance=(ClaimProvenance("reviewer", "reviewed"),)
            ),
        )
    ]
    delta = diff_evidence(before._store._graph, graph)["annotations"]
    assert len(delta["added"]) == len(delta["removed"]) == 1
    assert delta["added"][0]["constraint"]["provenance"] == [
        {"source": "reviewer", "justification": "reviewed"}
    ]
    assert delta["removed"][0]["constraint"]["provenance"] == []


def test_typed_policy_diffs_compare_meaning_and_freshness_not_saved_digests(tmp_path: Path) -> None:
    before, after = _engine(tmp_path / "before"), _engine(tmp_path / "after", prefix="\n")
    predicate = ConstraintPredicate(
        ParameterRef(0), "equals", (ConstraintLiteral("text", "allowed"),)
    )
    graph = after._store._graph
    graph.nodes["app:target"] = replace(
        graph.nodes["app:target"], parameters=(Parameter("value", default="'allowed'"),)
    )
    for engine in (before, after):
        assert engine.annotate_precondition("target", 0, predicate, semantics="python:text")
    assert compute_diff(before._store._graph, graph)["annotations"] == {"added": [], "removed": []}
    graph.nodes["app:target"] = replace(
        graph.nodes["app:target"], parameters=(Parameter("renamed"),)
    )
    delta = compute_diff(before._store._graph, graph)["annotations"]
    assert delta["added"][0]["requirement"]["stale"] is True
    assert delta["removed"][0]["requirement"]["stale"] is False
    assert "signature_sha256" not in delta["added"][0]["requirement"]


@pytest.mark.parametrize("change", ["predicate", "semantics", "assumptions", "missing_owner"])
def test_typed_policy_meaning_and_missing_owners_remain_visible(
    tmp_path: Path, change: str
) -> None:
    before, after = _engine(tmp_path / "before"), _engine(tmp_path / "after")
    for engine in (before, after):
        engine.annotate_precondition(
            "target",
            0,
            ConstraintPredicate(ParameterRef(0), "equals", (ConstraintLiteral("text", "safe"),)),
            semantics="text",
        )
    graph = after._store._graph
    annotation = graph.annotations["app:target"][0]
    policy = annotation.requirement
    assert policy is not None
    if change == "predicate":
        policy = replace(
            policy,
            predicate=ConstraintPredicate(
                ParameterRef(0), "equals", (ConstraintLiteral("text", "unsafe"),)
            ),
        )
    elif change == "semantics":
        policy = replace(policy, semantics="locale-text")
    elif change == "assumptions":
        policy = replace(policy, assumptions=("complete_callers",))
    else:
        graph.nodes.pop("app:target")
    graph.annotations["app:target"] = [replace(annotation, requirement=policy)]
    delta = diff_evidence(before._store._graph, graph)["annotations"]
    assert len(delta["added"]) == len(delta["removed"]) == 1
    if change == "missing_owner":
        assert delta["added"][0]["requirement"]["stale"] is True


def _engine(root: Path, *, prefix: str = "", calls: int = 2) -> QueryEngine:
    root.mkdir()
    source = prefix + "def target(value): return value\ndef caller(value):\n"
    source += "    target(value)\n" * calls
    (root / "app.py").write_text(source)
    (root / "support.py").write_text("# supporting evidence, with no calls\n")
    return QueryEngine.from_directory(str(root))


def _claims(engine: QueryEngine, values: tuple[str, ...], *, scoped: bool = False) -> None:
    sites = engine._store.call_sites("app:caller")
    for site, value in zip(sites, values, strict=True):
        assumptions = (
            (
                f"argument_mapping:{site.id}:0=0",
                f"identity_parameter_value:{site.id}:0",
                "complete_callers:app:target",
                "exclude_external_entrypoint:app:target",
            )
            if scoped
            else ()
        )
        engine.annotate_constraint(
            "caller",
            site.id,
            ConstraintPredicate(ArgumentRef(0), "equals", (ConstraintLiteral("text", value),)),
            semantics="python:text",
            reviewed=True,
            evidence=(ConstraintEvidence(site.location, site.source_sha256),),
            assumptions=assumptions,
        )


@pytest.mark.parametrize("prefix", ["", "\n\n\n"])
def test_relocated_reannotated_graphs_have_no_evidence_churn(tmp_path: Path, prefix: str) -> None:
    before, after = _engine(tmp_path / "before"), _engine(tmp_path / "after", prefix=prefix)
    for engine in (before, after):
        _claims(engine, ("alpha", "beta"), scoped=True)
        graph = engine._store._graph
        unit = graph.nodes["app:caller"]
        fact = EntrypointEvidence(unit.id, "heuristic", "review", unit.location)
        graph.add_entrypoint_evidence(fact)
        site = engine._store.call_sites("app:caller")[0]
        graph.add_entrypoint_evidence(
            replace(
                fact,
                rule="reference",
                details=(("evidence", fact.id), ("site", site.id), ("weight", 1)),
            )
        )
        graph.edges = [
            replace(edge, attributes=(*edge.attributes, ("site", site.id), ("entry", fact.id)))
            if edge.location == site.location
            else edge
            for edge in graph.edges
        ]
        graph.subgraphs["reviewed"] = {unit.id}
    result = diff_evidence(before._store._graph, after._store._graph)
    assert result == {
        "annotations": {"added": [], "removed": []},
        "relationship_guards": {"added": [], "removed": []},
        "call_sites": {"added": [], "removed": []},
        "parse_diagnostics": {"added": [], "removed": []},
        "entrypoint_evidence": {"added": [], "removed": []},
        "subgraphs": {},
    }


def test_swapping_claims_on_identical_calls_changes_their_occurrence_attachment(
    tmp_path: Path,
) -> None:
    before, after = _engine(tmp_path / "before"), _engine(tmp_path / "after")
    _claims(before, ("alpha", "beta"))
    _claims(after, ("beta", "alpha"))
    result = diff_evidence(before._store._graph, after._store._graph)
    assert result["call_sites"] == {"added": [], "removed": []}
    assert len(result["annotations"]["added"]) == len(result["annotations"]["removed"]) == 2
    attachments = {
        (
            item["constraint"]["call"]["occurrence"],
            item["constraint"]["predicate"]["values"][0]["value"],
        )
        for item in result["annotations"]["added"]
    }
    assert attachments == {(1, "beta"), (2, "alpha")}


def test_multisets_keep_duplicate_annotations_and_repeated_calls(tmp_path: Path) -> None:
    before, after = _engine(tmp_path / "before", calls=1), _engine(tmp_path / "after")
    annotation = Annotation(AnnotationKind.AUDIT_NOTE, "reviewed", "manual")
    before._store._graph.annotations["app:caller"] = [annotation]
    after._store._graph.annotations["app:caller"] = [annotation, annotation]
    result = compute_diff(before._store._graph, after._store._graph)
    assert len(result["annotations"]["added"]) == 1
    assert not result["annotations"]["removed"]
    assert [site["occurrence"] for site in result["call_sites"]["added"]] == [2]
    assert not result["call_sites"]["removed"]
    assert "Call sites: +1  -0" in format_diff(result)
    assert "Annotations: +1  -0" in format_diff(result)


def test_nested_clause_diffs_ignore_both_positions_and_preserve_multiplicity(
    tmp_path: Path,
) -> None:
    graphs = []
    for checkout, prefix in (("before", ""), ("after", "\n// moved\n")):
        roots = []
        for name in ("app", "dep"):
            root = tmp_path / checkout / name
            root.mkdir(parents=True)
            (root / "a.rs").write_text(
                prefix + "fn f() {\n"
                "#[cfg_attr(test, loop_invariant(true))]\n"
                "#[cfg_attr(test, loop_invariant(true))]\nwhile false {}\n}\n"
            )
            roots.append(SourceRoot(str(root), name))
        engine = QueryEngine.from_directory(
            roots[0].path, language="rust", source_policy=SourcePolicy(tuple(roots))
        )
        restored = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
        assert {
            n["id"] for n in restored.nodes_with_annotation(AnnotationKind.CONTRACT_CANDIDATE)
        } == {"app::a:f", "dep::a:f"}
        assert restored.annotations_of("app::a:f") == engine.annotations_of("app::a:f")
        graphs.append(restored._store._graph)
    before, after = graphs
    assert diff_evidence(before, after)["annotations"] == {"added": [], "removed": []}
    clauses = after.annotations["dep::a:f"]
    assert len(clauses) == 2
    clauses.pop()
    changes = diff_evidence(before, after)["annotations"]
    assert not changes["added"]
    (removed,) = changes["removed"]
    assert removed["scope"] == "loop"
    assert removed["possible_kind"] == "invariant"
    assert removed["confidence"] == "uncertain"
    assert removed["keyword"] == "loop_invariant"
    assert removed["guards"] == ["test"]
    assert removed["location"]["file_path"] == str(tmp_path / "before/dep/a.rs")
    assert removed["enclosing_location"]["end_line"] == 4
    for mutation in (
        {"guards": ("debug",)},
        {"scope": "body"},
        {"keyword": "invariant"},
        {"possible_kind": AnnotationKind.POSTCONDITION},
    ):
        changed = deepcopy(before)
        first = changed.annotations["dep::a:f"][0]
        changed.annotations["dep::a:f"][0] = replace(first, **mutation)
        diff = diff_evidence(before, changed)["annotations"]
        assert len(diff["added"]) == len(diff["removed"]) == 1


def test_freshness_changes_are_visible_without_comparing_claim_digests(tmp_path: Path) -> None:
    engine = _engine(tmp_path / "source", calls=1)
    _claims(engine, ("alpha",))
    before = engine._store._graph
    after = deepcopy(before)
    site = next(iter(after.call_sites.values()))
    after.source_digests[site.location.file_path] = "f" * 64
    result = diff_evidence(before, after)["annotations"]
    assert result["removed"][0]["constraint"]["active"]
    claim = result["added"][0]["constraint"]
    assert not claim["active"]
    assert claim["stale_reasons"] == ("evidence_file_changed",)
    assert "dependencies" not in claim
    after.call_sites.clear()
    missing = diff_evidence(before, after)["annotations"]["added"][0]["constraint"]
    assert missing["call"]["missing"]
    assert "call_site_missing" in missing["stale_reasons"]


def test_snapshot_round_trip_preserves_every_evidence_section(tmp_path: Path) -> None:
    engine = _engine(tmp_path / "source")
    _claims(engine, ("alpha", "beta"))
    graph = engine._store._graph
    graph.subgraphs["empty"] = set()
    restored = QueryEngine.from_snapshot(engine.to_snapshot())
    result = compute_diff(graph, restored._store._graph)
    assert all(
        not result[name][direction]
        for name in ("annotations", "call_sites", "parse_diagnostics", "entrypoint_evidence")
        for direction in ("added", "removed")
    )
    assert result["subgraphs"] == {}


def test_new_syntax_error_and_empty_named_subgraphs_are_reported(tmp_path: Path) -> None:
    engine = _engine(tmp_path / "source")
    before = engine._store._graph
    after = deepcopy(before)
    location = next(iter(after.call_sites.values())).location
    after.parse_diagnostics = [
        ParseDiagnostic("python", "python", location, "syntax_error", "new error")
    ]
    after.subgraphs["new"] = set()
    after.entrypoint_evidence.clear()
    result = compute_diff(before, after)
    assert result["parse_diagnostics"]["added"][0]["message"] == "new error"
    assert result["parse_diagnostics"]["added"][0]["location"] == {
        "file_path": location.file_path,
        "start_line": location.start_line,
        "end_line": location.end_line,
        "start_col": location.start_col,
        "end_col": location.end_col,
    }
    assert result["subgraphs"]["new"] == {
        "added": [],
        "removed": [],
        "created": True,
        "deleted": False,
    }
    reverse = compute_diff(after, before)
    assert reverse["subgraphs"]["new"]["deleted"]
    assert "Parse diagnostics: +1  -0" in format_diff(result)
    assert "Subgraph new (created): +0  -0" in format_diff(result)


def test_binding_confidence_and_annotation_attribution_are_semantic_changes(tmp_path: Path) -> None:
    engine = _engine(tmp_path / "source")
    before = engine._store._graph
    before.annotations["app:caller"] = [Annotation(AnnotationKind.AUDIT_NOTE, "note", "manual")]
    after = deepcopy(before)
    after.edges = [replace(edge, confidence=EdgeConfidence.UNCERTAIN) for edge in after.edges]
    after.annotations["app:caller"] = [Annotation(AnnotationKind.AUDIT_NOTE, "note", "preanalysis")]
    result = diff_evidence(before, after)
    assert result["annotations"]["removed"][0]["source"] == "manual"
    assert result["annotations"]["added"][0]["source"] == "preanalysis"
    assert len(result["call_sites"]["added"]) == len(result["call_sites"]["removed"]) == 2


def test_named_root_evidence_without_calls_remains_portable_and_distinct(tmp_path: Path) -> None:
    graphs = []
    for checkout in ("before", "after"):
        root = tmp_path / checkout
        app, dep = root / "app", root / "dep"
        app.mkdir(parents=True)
        dep.mkdir()
        for directory in (app, dep):
            (directory / "same.py").write_text("def guard(value): return value\n")
        engine = QueryEngine.from_directory(
            str(app),
            source_policy=SourcePolicy((SourceRoot(str(app), "app"), SourceRoot(str(dep), "dep"))),
        )
        graph = engine._store._graph
        for owner in ("app::same:guard", "dep::same:guard"):
            graph.annotations[owner] = [Annotation(AnnotationKind.AUDIT_NOTE, owner, "manual")]
        graphs.append(graph)
    assert diff_evidence(*graphs)["annotations"] == {"added": [], "removed": []}
    graphs[1].annotations["dep::same:guard"][0] = Annotation(
        AnnotationKind.AUDIT_NOTE, "changed", "manual"
    )
    change = diff_evidence(*graphs)["annotations"]["added"][0]
    assert change["node"]["source"] == {"root": "dep", "relative": "same.py"}


def test_evidence_nesting_has_an_explicit_bound() -> None:
    assert _value((EdgeConfidence.CERTAIN, None, 1, 1.5, False)) == ["certain", None, 1, 1.5, False]
    value: object = "leaf"
    for _ in range(512):
        value = (value,)
    assert _value(value) is not None
    with pytest.raises(ValueError, match="nesting exceeds 512"):
        _value((value,))
    with pytest.raises(TypeError, match="Unsupported diff evidence"):
        _value(object())
    cyclic: list[object] = []
    cyclic.append(cyclic)
    with pytest.raises(ValueError, match="nesting exceeds 512"):
        _value(cyclic)
    expression = ConstraintBoolean("true")
    for _ in range(128):
        expression = ConstraintBoolean("not", (expression,))
    encoded = _value(expression)
    assert isinstance(encoded, dict)
    assert encoded["operation"] == "not"


def test_anonymous_caller_positions_do_not_change_call_identity(tmp_path: Path) -> None:
    graphs = []
    for name, prefix in (("before", ""), ("after", "\n\n")):
        root = tmp_path / name
        root.mkdir()
        (root / "app.py").write_text(
            prefix + "def target(value): return value\nfn = lambda value: target(value)\n"
        )
        graphs.append(QueryEngine.from_directory(str(root))._store._graph)
    assert diff_evidence(*graphs)["call_sites"] == {"added": [], "removed": []}


def test_diff_type_nesting_has_an_explicit_bound() -> None:
    reference = TypeRef("leaf")
    for _ in range(128):
        reference = TypeRef("outer", generic_args=(reference,))
    summary = _type_summary(reference)
    for _ in range(128):
        assert summary is not None
        summary = summary["generic_args"][0]
    assert summary == {"name": "leaf", "module": None, "generic_args": []}
    with pytest.raises(ValueError, match="Diff type nesting exceeds 128"):
        _type_summary(TypeRef("outer", generic_args=(reference,)))


def test_colocated_entrypoint_facts_do_not_sort_by_checkout_derived_hashes() -> None:
    graphs = []
    for root in ("/old", "/new"):
        location = SourceLocation(f"{root}/app.py", 1, 1)
        unit = CodeUnit("app:caller", "caller", NodeKind.FUNCTION, location)
        graph = CodeGraph(root_path=root, nodes={unit.id: unit})
        for weight in (1, 2):
            fact = EntrypointEvidence(
                unit.id, "heuristic", "rule", location, details=(("weight", weight),)
            )
            graph.add_entrypoint_evidence(fact)
        graphs.append(graph)
    assert diff_evidence(*graphs)["entrypoint_evidence"] == {"added": [], "removed": []}


def test_semantic_record_keys_ignore_nested_dictionary_field_order() -> None:
    before = {"call": {"caller": "app:run", "syntax": "target(value)"}, "active": True}
    after = {"active": True, "call": {"syntax": "target(value)", "caller": "app:run"}}
    assert _multiset([(before, None)], [(after, None)]) == {"added": [], "removed": []}


def test_added_claims_keep_scoped_assumptions_and_opaque_names(tmp_path: Path) -> None:
    engine = _engine(tmp_path / "source")
    before = deepcopy(engine._store._graph)
    _claims(engine, ("alpha", "beta"), scoped=True)
    graph = engine._store._graph
    annotation = graph.annotations["app:caller"][0]
    claim = annotation.constraint
    assert claim is not None
    graph.annotations["app:caller"][0] = replace(
        annotation,
        constraint=replace(
            claim,
            assumptions=(
                *claim.assumptions,
                "complete_callers",
                "deployment:staging",
                "argument_mapping:call:ffffffffffffffffffffffff:0=0",
            ),
        ),
    )
    records = diff_evidence(before, graph)["annotations"]["added"]
    added = next(
        record["constraint"]
        for record in records
        if record["constraint"]["call"]["occurrence"] == 1
    )
    assumptions = added["assumptions"]
    assert "complete_callers" in assumptions and "deployment:staging" in assumptions
    mappings = [
        item
        for item in assumptions
        if isinstance(item, dict) and item.get("assumption") == "argument_mapping"
    ]
    assert any(item["call"] == {"missing": True} for item in mappings)
    current = next(item for item in mappings if "occurrence" in item["call"])
    assert current["call"]["occurrence"] == 1 and current["argument"] == "0=0"
    identity = next(
        item
        for item in assumptions
        if isinstance(item, dict) and item.get("assumption") == "identity_parameter_value"
    )
    assert identity["call"]["occurrence"] == 1 and identity["argument"] == "0"
    scoped = [item for item in assumptions if isinstance(item, dict) and "node" in item]
    assert {item["assumption"] for item in scoped} == {
        "complete_callers",
        "exclude_external_entrypoint",
    }
    assert all(item["node"]["name"] == "target" for item in scoped)


def test_added_calls_and_entrypoint_details_keep_operands_and_references(tmp_path: Path) -> None:
    engine = _engine(tmp_path / "source", calls=1)
    graph = engine._store._graph
    site = engine._store.call_sites("app:caller")[0]
    fact = EntrypointEvidence("app:caller", "heuristic", "observed", site.location)
    graph.add_entrypoint_evidence(fact)
    graph.add_entrypoint_evidence(
        replace(
            fact, rule="linked", details=(("site", site.id), ("parent", fact.id), ("weight", 7))
        )
    )
    result = diff_evidence(CodeGraph(), graph)
    call = result["call_sites"]["added"][0]
    assert call["arguments"] == [
        {
            "index": 0,
            "expression": "value",
            "expression_bytes": None,
            "kind": "positional",
            "name": None,
        }
    ]
    linked = next(
        item for item in result["entrypoint_evidence"]["added"] if item["rule"] == "linked"
    )
    details = dict(linked["details"])
    assert details["weight"] == 7
    assert details["site"]["call"]["syntax"] == "target(value)"
    assert details["site"]["call"]["occurrence"] == 1
    assert details["parent"]["entrypoint"]["rule"] == "observed"


def test_same_line_calls_follow_source_columns(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    (root / "app.py").write_text(
        "def target(value): return value\n"
        "def caller(value): target(value); target(value); target(value); target(value)\n"
    )
    graph = QueryEngine.from_directory(str(root))._store._graph
    calls = diff_evidence(CodeGraph(), graph)["call_sites"]["added"]
    assert [
        item["occurrence"] for item in sorted(calls, key=lambda item: item["location"]["start_col"])
    ] == [1, 2, 3, 4]


def test_overloaded_nodes_and_repeated_facts_follow_source_columns() -> None:
    graph = CodeGraph(root_path="/source")
    for column, label in ((10, "second"), (2, "first")):
        location = SourceLocation("/source/app.py", 1, 1, column, column + 1)
        unit = CodeUnit(f"app:target@1_{column}", "target", NodeKind.FUNCTION, location)
        graph.nodes[unit.id] = unit
        graph.annotations[unit.id] = [Annotation(AnnotationKind.AUDIT_NOTE, label, "manual")]
        fact = EntrypointEvidence(None, "heuristic", "registration", location, binding="unresolved")
        graph.add_entrypoint_evidence(fact)
    module = CodeUnit("app", "app", NodeKind.MODULE, SourceLocation("/source/app.py", 1, 1))
    graph.nodes[module.id] = module
    graph.annotations[module.id] = [Annotation(AnnotationKind.AUDIT_NOTE, "module", "manual")]
    result = diff_evidence(CodeGraph(), graph)
    nodes = {item["description"]: item["node"] for item in result["annotations"]["added"]}
    assert nodes["first"]["name"] == nodes["second"]["name"] == "target"
    assert nodes["first"]["occurrence"] == 1 and nodes["second"]["occurrence"] == 2
    assert nodes["module"]["name"] == "app"
    facts = result["entrypoint_evidence"]["added"]
    assert {(item["location"]["start_col"], item["occurrence"]) for item in facts} == {
        (2, 1),
        (10, 2),
    }


def test_literal_at_digit_names_and_their_owners_are_preserved() -> None:
    graph = CodeGraph(root_path="/source")
    names = (
        ("Owner@123", "Owner@123", 0),
        ("Owner@123.target", "target", 2),
        ("literal@7@1_10", "literal@7", 10),
        ("binding@1_15", "inner@7", 15),
        ("$lambda@1_20", "$lambda@1_20", 20),
        ("$money@123", "$money@123", 25),
    )
    for local, name, column in names:
        unit = CodeUnit(
            f"app:{local}",
            name,
            NodeKind.FUNCTION,
            SourceLocation("/source/app.sql", 1, 1, column, column + 1),
        )
        graph.nodes[unit.id] = unit
        graph.annotations[unit.id] = [Annotation(AnnotationKind.AUDIT_NOTE, name, "manual")]
    records = diff_evidence(CodeGraph(), graph)["annotations"]["added"]
    canonical = {item["description"]: item["node"]["name"] for item in records}
    assert canonical == {
        "Owner@123": "Owner@123",
        "target": "Owner@123.target",
        "literal@7": "literal@7",
        "inner@7": "binding",
        "$lambda@1_20": "$lambda",
        "$money@123": "$money@123",
    }


def test_repeated_references_keep_distinct_guard_occurrences(tmp_path: Path) -> None:
    def snapshot(name: str, prefix: str, guard: str) -> QueryEngine:
        folder = tmp_path / name
        folder.mkdir()
        (folder / "app.c").write_text(
            prefix + "void tick(void) {}\nvoid run(void) {\n"
            "  register_cb(tick);\n#if ENABLED\n  register_cb(tick);\n#endif\n"
            + guard
            + "\n  register_cb(tick);\n"
            + ("#endif\n" if guard else "")
            + "}\n"
        )
        return QueryEngine.from_directory(str(folder), "c", strict=True)

    before = snapshot("old", "", "#if SECOND")
    moved = snapshot("new", "\n\n", "#if SECOND")
    assert moved.diff_against(before)["relationship_guards"] == {"added": [], "removed": []}
    diff = snapshot("changed", "", "").diff_against(before)
    assert diff["relationship_guards"]["added"] == []
    (row,) = diff["relationship_guards"]["removed"]
    assert row["kind"] == "references" and row["occurrence"] == 3
    assert row["conditional_guards"] == [{"expression": "SECOND", "value": True}]
    assert row["location"]["start_line"] == 8
    assert diff["edges"] == {"added": [], "removed": []}


def test_reference_order_uses_columns_instead_of_graph_insertion_order() -> None:
    location = SourceLocation("/source/app.c", 1, 1)
    graph = CodeGraph(language="c", root_path="/source")
    graph.nodes = {
        f"app:{name}": CodeUnit(f"app:{name}", name, NodeKind.FUNCTION, location)
        for name in ("caller", "work")
    }
    later = CodeEdge(
        "app:caller",
        "app:work",
        EdgeKind.REFERENCES,
        location=replace(location, start_col=32),
        attributes=(("conditional_guards", '[{"expression":"FEATURE","value":true}]'),),
    )
    earlier = replace(later, location=replace(location, start_col=8), attributes=())
    graph.edges.extend([later, earlier])
    (record,) = diff_evidence(CodeGraph(), graph)["relationship_guards"]["added"]
    assert record["occurrence"] == 2
    reordered = deepcopy(graph)
    reordered.edges[:] = [replace(earlier, location=location), later]
    assert diff_evidence(graph, reordered)["relationship_guards"] == {"added": [], "removed": []}


@pytest.mark.parametrize("located", [False, True], ids=["unlocated", "same-position"])
def test_relationship_ties_use_decoded_guards_and_confidence(located: bool) -> None:
    location = SourceLocation("/source/app.cpp", 2, 2, 7)
    graph = CodeGraph(language="cpp", root_path="/source")
    graph.nodes = {
        f"app:{name}": CodeUnit(f"app:{name}", name, NodeKind.CLASS, location)
        for name in ("Child", "Base")
    }
    plain = CodeEdge(
        "app:Child", "app:Base", EdgeKind.INHERITS, location=location if located else None
    )
    first = replace(
        plain, attributes=(("conditional_guards", '[{"expression":"A","value":true}]'),)
    )
    inferred = replace(first, confidence=EdgeConfidence.INFERRED)
    second = replace(
        plain, attributes=(("conditional_guards", '[{"expression":"B","value":true}]'),)
    )
    graph.edges.extend((plain, first, inferred, second))
    reordered = deepcopy(graph)
    # Equivalent JSON with a different key order must not affect the tie-breaker.
    equivalent = replace(
        first, attributes=(("conditional_guards", '[{"value":true,"expression":"A"}]'),)
    )
    reordered.edges[:] = [second, inferred, equivalent, plain]
    assert diff_evidence(graph, reordered)["relationship_guards"] == {"added": [], "removed": []}

    reordered.edges[0] = replace(
        second, attributes=(("conditional_guards", '[{"expression":"C","value":true}]'),)
    )
    delta = diff_evidence(graph, reordered)["relationship_guards"]
    for side, expression in (("removed", "B"), ("added", "C")):
        (record,) = delta[side]
        assert record["occurrence"] == 4 and record["confidence"] == "certain"
        assert record["conditional_guards"] == [{"expression": expression, "value": True}]
        assert ("location" in record) is located
