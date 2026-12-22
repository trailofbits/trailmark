"""Dafny source clauses remain evidence on their declarations through graph export."""

import json
from pathlib import Path

import pytest

from trailmark.models import Annotation, AnnotationKind, CodeGraph, EdgeKind, SourceLocation
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine
from trailmark.storage.graph_store import GraphStore

pytestmark = pytest.mark.mutation_fast


def test_source_contracts_survive_directory_queries_and_snapshots(tmp_path: Path) -> None:
    directory = tmp_path / "lib"
    directory.mkdir()
    path = directory / "Example.dfy"
    path.write_text(
        "predicate Valid(n:int) { n > 0 }\n"
        "method Run(n:int) returns (m:int)\n"
        "  requires n > 0\n"
        "  requires Valid(n)\n"
        "  ensures Valid(m)\n"
        "  /* π */ ensures m >=\n"
        "    n\n"
        "{ m := n; }\n"
    )
    graph = parse_directory(str(tmp_path), "dafny", strict=True)
    owner = "lib.Example:Run"
    store = GraphStore(graph)
    annotations = store.annotations_for(owner)
    assert [a.kind for a in annotations] == [
        AnnotationKind.PRECONDITION,
        AnnotationKind.PRECONDITION,
        AnnotationKind.POSTCONDITION,
        AnnotationKind.POSTCONDITION,
    ]
    assert [a.description for a in annotations] == [
        "requires n > 0",
        "requires Valid(n)",
        "ensures Valid(m)",
        "ensures m >=\n    n",
    ]
    assert all(a.source == "parser:dafny" and a.requirement is None for a in annotations)
    assert annotations[-1].location == SourceLocation(str(path), 6, 7, 11, 5)
    assert [u.id for u in store.nodes_with_annotation(AnnotationKind.POSTCONDITION)] == [owner]
    assert [
        (e.kind, e.location.start_line, dict(e.attributes)["reference_context"])
        for e in graph.edges
        if e.source_id == owner and e.location
    ] == [(EdgeKind.REFERENCES, 4, "contract"), (EdgeKind.REFERENCES, 5, "contract")]
    engine = QueryEngine.from_graph(graph)
    assert engine.check_preconditions("Run") == []
    assert engine.annotations_of("Run", AnnotationKind.PRECONDITION)[0] == {
        "kind": "precondition",
        "source": "parser:dafny",
        "description": "requires n > 0",
        "location": {
            "file_path": str(path),
            "start_line": 3,
            "end_line": 3,
            "start_col": 2,
            "end_col": 16,
        },
    }
    assert "annotations" not in json.loads(engine.to_json())
    restored = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    assert restored.annotations_of(owner) == engine.annotations_of(owner)
    restored.clear_annotations(owner, AnnotationKind.PRECONDITION)
    assert len(restored.annotations_of(owner)) == 2
    assert len(engine.annotations_of(owner)) == 4


def test_clause_scope_duplicates_iterators_and_false_positive_controls(tmp_path: Path) -> None:
    path = tmp_path / "Terms.dfy"
    path.write_text(
        "method Run() ensures true ensures true {\n"
        '  print "requires false"; // ensures false\n'
        "  forall i: int | i > 0 ensures i > 0 {}\n"
        "  var f := (n: int) requires n > 0 => n;\n"
        "}\n"
        "iterator Items(n:int) yields (v:int) requires n > 0 yield requires true "
        "yield ensures v > 0 ensures true {}\n"
        "class C { constructor(n:int) requires n >= 0 {} }\n"
        "lemma L(n:int) ensures n == n {}\n"
    )
    graph = parse_file(str(path), "dafny", strict=True)
    assert {
        owner: [a.description for a in items] for owner, items in graph.annotations.items()
    } == {
        "Terms:Run": ["ensures true", "ensures true"],
        "Terms:Items": [
            "requires n > 0",
            "yield requires true",
            "yield ensures v > 0",
            "ensures true",
        ],
        "Terms:C.<constructor>": ["requires n >= 0"],
        "Terms:L": ["ensures n == n"],
    }
    assert len({a.location for a in graph.annotations["Terms:Run"]}) == 2
    assert [a.kind.value for a in graph.annotations["Terms:Items"]] == [
        "precondition",
        "precondition",
        "postcondition",
        "postcondition",
    ]


def test_bad_clause_is_ignored_and_bad_body_does_not_erase_intact_clauses(tmp_path: Path) -> None:
    path = tmp_path / "Broken.dfy"
    path.write_text("method Broken(x:int) requires x > ensures x == 1 {}\n")
    graph = parse_file(str(path), "dafny")
    assert graph.parse_diagnostics and not graph.annotations
    path.write_text("method Good(x:int) requires x > 0 ensures x >= 0 { ??? }\n")
    graph = parse_file(str(path), "dafny")
    assert graph.parse_diagnostics
    assert [a.description for a in graph.annotations["Broken:Good"]] == [
        "requires x > 0",
        "ensures x >= 0",
    ]


def test_legacy_annotation_snapshots_and_span_validation(tmp_path: Path) -> None:
    path = tmp_path / "Spec.dfy"
    path.write_text("method Run() requires true {}\n")
    graph = parse_file(str(path), strict=True)
    graph.add_annotation("Spec:Run", Annotation(AnnotationKind.AUDIT_NOTE, "prose", "manual"))
    snapshot = json.loads(QueryEngine.from_graph(graph).to_snapshot())
    clause, manual = snapshot["graph"]["annotations"]["Spec:Run"]
    assert "location" not in manual
    assert CodeGraph.from_snapshot(snapshot).annotations == graph.annotations
    with pytest.raises(ValueError, match="SourceLocation"):
        Annotation(AnnotationKind.AUDIT_NOTE, "text", "manual", location="bad")  # ty: ignore[invalid-argument-type]
    clause["location"]["start_col"] = -1
    with pytest.raises(ValueError):
        CodeGraph.from_snapshot(snapshot)
    clause.pop("location")
    manual.pop("description")
    with pytest.raises(ValueError):
        CodeGraph.from_snapshot(snapshot)
