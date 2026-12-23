"""Tests for Trailmark data models."""

from __future__ import annotations

from dataclasses import FrozenInstanceError, fields, replace
from inspect import signature, unwrap
from typing import Any

import pytest

from trailmark.models import (
    Annotation,
    AnnotationKind,
    AssetValue,
    BranchInfo,
    CallGroup,
    CallMetrics,
    CallStructure,
    CodeEdge,
    CodeGraph,
    CodeUnit,
    EdgeConfidence,
    EdgeKind,
    EntrypointKind,
    EntrypointTag,
    ExceptionEvent,
    ExceptionEventKind,
    NodeKind,
    NodeOrigin,
    Parameter,
    ParseDiagnostic,
    SourceLocation,
    TrustLevel,
    TypeParameter,
    TypeRef,
)
from trailmark.models.entrypoints import EntrypointEvidence


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    "cls", [CodeEdge, SourceLocation, CodeUnit, TypeRef, TypeParameter, Parameter, BranchInfo]
)
def test_bulk_constructors_match_dataclass_field_order_defaults_and_keyword_binding(
    cls: Any,
) -> None:
    generated = unwrap(cls.__init__)
    assert generated is not cls.__init__
    assert signature(cls.__init__, follow_wrapped=False) == signature(generated)
    values = {f.name: object() for f in fields(cls)}
    expected = cls.__new__(cls)
    generated(expected, **values)
    assert list(vars(cls(*values.values())).items()) == list(vars(expected).items())
    assert vars(cls(**dict(reversed(values.items())))) == vars(expected)


def _make_location(
    file_path: str = "test.py",
    start_line: int = 1,
    end_line: int = 10,
) -> SourceLocation:
    return SourceLocation(
        file_path=file_path,
        start_line=start_line,
        end_line=end_line,
    )


def _make_unit(
    node_id: str = "mod:func",
    name: str = "func",
    kind: NodeKind = NodeKind.FUNCTION,
) -> CodeUnit:
    return CodeUnit(
        id=node_id,
        name=name,
        kind=kind,
        location=_make_location(),
    )


@pytest.mark.mutation_fast
def test_standalone_specification_snapshot_preserves_clause_position() -> None:
    unit = _make_unit("spec:read#specification", "read", NodeKind.SPECIFICATION)
    graph = CodeGraph(nodes={unit.id: unit})
    clause = Annotation(
        AnnotationKind.PRECONDITION,
        "requires x > 0",
        "parser:verus",
        location=SourceLocation("test.py", 2, 2, 4, 18),
    )
    graph.add_annotation(unit.id, clause)
    restored = CodeGraph.from_snapshot(graph.to_snapshot())
    assert restored.nodes[unit.id].kind.value == "specification"
    assert restored.annotations == {unit.id: [clause]}


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    "fields",
    [
        {"kind": AnnotationKind.CONTRACT_CANDIDATE},
        {"kind": AnnotationKind.CONTRACT_CANDIDATE, "possible_kind": AnnotationKind.ASSERTION},
        {
            "kind": AnnotationKind.CONTRACT_CANDIDATE,
            "possible_kind": AnnotationKind.FINDING,
            "confidence": "uncertain",
        },
        {
            "kind": AnnotationKind.CONTRACT_CANDIDATE,
            "possible_kind": ["precondition"],
            "confidence": "uncertain",
        },
        {
            "kind": AnnotationKind.CONTRACT_CANDIDATE,
            "possible_kind": AnnotationKind.PRECONDITION,
            "confidence": "certain",
        },
        {"possible_kind": AnnotationKind.ASSUMPTION},
        {"confidence": "uncertain"},
        {"keyword": "  "},
        {"keyword": 1},
        {"scope": "unknown"},
        {"guards": ["cfg"]},
        {"guards": ("cfg", " ")},
        {"guards": (True,)},
        {"enclosing_location": "loop"},
        {"location": None, "enclosing_location": SourceLocation("a.rs", 2, 3)},
        {"enclosing_location": SourceLocation("b.rs", 2, 3)},
        {"enclosing_location": SourceLocation("a.rs", 2, 3, 4, 9)},
        {"enclosing_location": SourceLocation("a.rs", 3, 4)},
        {"enclosing_location": SourceLocation("a.rs", 1, 2)},
        {"enclosing_location": SourceLocation("a.rs", 2, 3, 0, 7)},
        {
            "location": SourceLocation("a.rs", 2, 3),
            "enclosing_location": SourceLocation("a.rs", 2, 3, 0, 8),
        },
    ],
)
def test_rejects_inconsistent_verification_metadata(fields: dict[str, Any]) -> None:
    clause = Annotation(
        AnnotationKind.INVARIANT,
        "invariant x",
        "parser:verus",
        location=SourceLocation("a.rs", 2, 3, 3, 8),
    )
    with pytest.raises(ValueError):
        replace(clause, **fields)


@pytest.mark.mutation_fast
def test_enclosing_spans_allow_equal_boundaries_and_multiline_ranges() -> None:
    inner = SourceLocation("a.rs", 2, 3, 3, 8)
    clause = Annotation(
        AnnotationKind.INVARIANT,
        "invariant x",
        "parser:verus",
        location=inner,
        enclosing_location=inner,
    )
    for outer in [inner, SourceLocation("a.rs", 2, 3), SourceLocation("a.rs", 1, 4, 10, 0)]:
        assert replace(clause, enclosing_location=outer).enclosing_location == outer


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    "value,field",
    [
        (TypeRef("T"), "name"),
        (TypeParameter("T"), "name"),
        (Parameter("value"), "name"),
        (BranchInfo(_make_location(), "value > 0"), "condition"),
        (_make_unit(), "name"),
        (CallMetrics("a:f", "a", _make_location(), 1, 0, 1, False), "caller_count"),
        (CallGroup(("a", "b"), (("a:f", "b:g"), ("b:g", "a:f"))), "members"),
        (CallStructure(0, (), (), ()), "functions"),
        (Annotation(AnnotationKind.AUDIT_NOTE, "review", "manual"), "description"),
        (EntrypointTag(EntrypointKind.API), "description"),
        (EntrypointEvidence("mod:func", "reference", "literal", _make_location()), "rule"),
        (
            ParseDiagnostic("python", "python", _make_location(), "syntax_error", "invalid"),
            "message",
        ),
        (CodeGraph(language="python").exception_support()[0], "notes"),
    ],
    ids=[
        "type",
        "generic",
        "parameter",
        "branch",
        "unit",
        "call-metrics",
        "call-group",
        "call-structure",
        "annotation",
        "entrypoint",
        "evidence",
        "diagnostic",
        "exception-support",
    ],
)
def test_public_value_records_reject_reassignment(value: object, field: str) -> None:
    with pytest.raises(FrozenInstanceError):
        setattr(value, field, getattr(value, field))


class TestSourceLocation:
    def test_basic_creation(self) -> None:
        loc = _make_location("foo.py", 5, 10)
        assert loc.file_path == "foo.py"
        assert loc.start_line == 5
        assert loc.end_line == 10
        assert loc.start_col is None

    def test_with_columns(self) -> None:
        loc = SourceLocation("f.py", 1, 1, start_col=0, end_col=10)
        assert loc.start_col == 0
        assert loc.end_col == 10

    def test_frozen(self) -> None:
        loc = _make_location()
        try:
            loc.file_path = "other.py"  # type: ignore[misc]  # ty: ignore[invalid-assignment]
            assert False, "Should be frozen"  # noqa: B011
        except AttributeError:
            pass


class TestTypeRef:
    def test_simple_type(self) -> None:
        t = TypeRef(name="int")
        assert t.name == "int"
        assert t.module is None
        assert t.generic_args == ()

    def test_generic_type(self) -> None:
        inner = TypeRef(name="int")
        t = TypeRef(name="list", generic_args=(inner,))
        assert len(t.generic_args) == 1
        assert t.generic_args[0].name == "int"


class TestTypeParameter:
    def test_type_parameter_defaults(self) -> None:
        p = TypeParameter(name="T")
        assert p.name == "T"
        assert p.constraints == ()
        assert p.default is None
        assert p.variance is None

    def test_type_parameter_with_constraint(self) -> None:
        p = TypeParameter(name="T", constraints=(TypeRef(name="Sized"),))
        assert p.constraints[0].name == "Sized"


class TestParameter:
    def test_untyped(self) -> None:
        p = Parameter(name="x")
        assert p.name == "x"
        assert p.type_ref is None
        assert p.default is None

    def test_typed_with_default(self) -> None:
        p = Parameter(
            name="x",
            type_ref=TypeRef(name="int"),
            default="42",
        )
        assert p.type_ref is not None
        assert p.type_ref.name == "int"
        assert p.default == "42"


class TestCodeUnit:
    def test_function(self) -> None:
        unit = _make_unit()
        assert unit.kind == NodeKind.FUNCTION
        assert unit.origin == NodeOrigin.SOURCE
        assert unit.type_parameters == ()
        assert unit.attributes == ()
        assert unit.cyclomatic_complexity is None
        assert unit.branches == ()

    def test_with_complexity(self) -> None:
        unit = CodeUnit(
            id="mod:f",
            name="f",
            kind=NodeKind.FUNCTION,
            location=_make_location(),
            cyclomatic_complexity=5,
            branches=(
                BranchInfo(
                    location=_make_location(),
                    condition="x > 0",
                ),
            ),
        )
        assert unit.cyclomatic_complexity == 5
        assert len(unit.branches) == 1

    def test_proxy_node(self) -> None:
        unit = CodeUnit(
            id="proxy.unresolved:mod:missing",
            name="mod:missing",
            kind=NodeKind.PROXY,
            location=_make_location(),
            origin=NodeOrigin.PROXY,
            attributes=(("raw_symbol", "mod:missing"),),
        )
        assert unit.kind == NodeKind.PROXY
        assert unit.origin == NodeOrigin.PROXY
        assert unit.attributes[0] == ("raw_symbol", "mod:missing")


class TestCallResolution:
    @pytest.mark.mutation_fast
    def test_unresolved_calls_include_missing_and_unresolved_proxy_targets(self) -> None:
        source = _make_unit("f", "f")
        unresolved = _make_unit("proxy:unknown", "unknown", kind=NodeKind.PROXY)
        unresolved = CodeUnit(
            id=unresolved.id,
            name=unresolved.name,
            kind=unresolved.kind,
            location=unresolved.location,
            attributes=(("proxy_kind", "unresolved"),),
        )
        external = _make_unit("proxy:external", "external", kind=NodeKind.PROXY)
        edges = [
            CodeEdge("f", "missing", EdgeKind.CALLS),
            CodeEdge("f", unresolved.id, EdgeKind.CALLS),
            CodeEdge("f", external.id, EdgeKind.CALLS),
            CodeEdge("f", "f", EdgeKind.CALLS),
            CodeEdge("f", "missing", EdgeKind.TYPE_USES),
        ]
        graph = CodeGraph(nodes={n.id: n for n in (source, unresolved, external)}, edges=edges)
        assert graph.unresolved_calls() == edges[:2]
        assert graph.edges == edges
        assert CodeGraph().unresolved_calls() == []


class TestCodeEdge:
    def test_state_access_edges_merge_with_locations(self) -> None:
        state = CodeUnit(
            id="token:Token.balance",
            name="balance",
            kind=NodeKind.STATE_VARIABLE,
            location=_make_location(),
            attributes=(("declared_type", "uint256"),),
        )
        accesses = [
            CodeEdge("token:Token.transfer", state.id, kind, location=_make_location())
            for kind in (EdgeKind.READS, EdgeKind.WRITES)
        ]
        graph = CodeGraph()
        graph.merge(CodeGraph(nodes={state.id: state}, edges=accesses))
        assert graph.nodes[state.id] == state
        assert graph.nodes[state.id].kind.value == "state_variable"
        assert [edge.kind.value for edge in graph.edges] == ["reads", "writes"]
        assert all(edge.location == _make_location() for edge in graph.edges)

    def test_call_edge(self) -> None:
        edge = CodeEdge(
            source_id="mod:a",
            target_id="mod:b",
            kind=EdgeKind.CALLS,
        )
        assert edge.confidence == EdgeConfidence.CERTAIN

    def test_uncertain_edge(self) -> None:
        edge = CodeEdge(
            source_id="mod:a",
            target_id="mod:b",
            kind=EdgeKind.CALLS,
            confidence=EdgeConfidence.UNCERTAIN,
        )
        assert edge.confidence == EdgeConfidence.UNCERTAIN

    def test_new_edge_kinds_and_attributes(self) -> None:
        edge = CodeEdge(
            source_id="src:f",
            target_id="bin.app:f",
            kind=EdgeKind.CORRESPONDS_TO,
            attributes=(("artifact", "app"),),
        )
        assert edge.kind == EdgeKind.CORRESPONDS_TO
        assert edge.attributes == (("artifact", "app"),)

    def test_all_graph_model_edge_kinds(self) -> None:
        assert EdgeKind.RESOLVES_TO.value == "resolves_to"
        assert EdgeKind.TYPE_USES.value == "type_uses"
        assert EdgeKind.SPECIALIZES.value == "specializes"
        assert EdgeKind.CORRESPONDS_TO.value == "corresponds_to"


class TestAnnotations:
    def test_annotation(self) -> None:
        ann = Annotation(
            kind=AnnotationKind.ASSUMPTION,
            description="x is positive",
            source="docstring",
        )
        assert ann.kind == AnnotationKind.ASSUMPTION

    def test_entrypoint_tag_defaults(self) -> None:
        tag = EntrypointTag(kind=EntrypointKind.USER_INPUT)
        assert tag.trust_level == TrustLevel.UNTRUSTED_EXTERNAL
        assert tag.asset_value == AssetValue.LOW


class TestCodeGraph:
    @pytest.mark.mutation_fast
    def test_merge_source_file_counts(self) -> None:
        graph = CodeGraph(source_file_counts={"python": 2, "go": 0})
        other = CodeGraph(source_file_counts={"python": 1, "rust": 3})
        graph.merge(other)
        assert graph.source_file_counts == {"python": 3, "go": 0, "rust": 3}
        assert other.source_file_counts == {"python": 1, "rust": 3}

    def test_empty_graph(self) -> None:
        g = CodeGraph()
        assert len(g.nodes) == 0
        assert len(g.edges) == 0

    @pytest.mark.mutation_fast
    def test_graph_repr_omits_parse_caches_and_snapshot_metadata(self) -> None:
        graph = CodeGraph(language="python")
        before = repr(graph)
        graph._parse_state.resolved_type_files.add("precomputed.py")
        graph._snapshot_provenance["source_revision"] = "revision"
        assert repr(graph) == before

    def test_add_annotation(self) -> None:
        g = CodeGraph(nodes={"a": _make_unit("a", "a")})
        ann = Annotation(
            kind=AnnotationKind.ASSUMPTION,
            description="x > 0",
            source="test",
        )
        g.add_annotation("a", ann)
        assert len(g.annotations["a"]) == 1
        assert g.annotations["a"][0] == ann

    def test_add_annotation_creates_list(self) -> None:
        g = CodeGraph()
        ann = Annotation(
            kind=AnnotationKind.PRECONDITION,
            description="not null",
            source="test",
        )
        g.add_annotation("x", ann)
        assert "x" in g.annotations
        assert g.annotations["x"] == [ann]

    def test_add_annotation_appends(self) -> None:
        g = CodeGraph()
        a1 = Annotation(
            kind=AnnotationKind.ASSUMPTION,
            description="first",
            source="test",
        )
        a2 = Annotation(
            kind=AnnotationKind.INVARIANT,
            description="second",
            source="test",
        )
        g.add_annotation("n", a1)
        g.add_annotation("n", a2)
        assert len(g.annotations["n"]) == 2

    def test_clear_annotations_all(self) -> None:
        g = CodeGraph()
        g.add_annotation(
            "a",
            Annotation(
                kind=AnnotationKind.ASSUMPTION,
                description="test",
                source="test",
            ),
        )
        g.clear_annotations("a")
        assert "a" not in g.annotations

    @pytest.mark.mutation_fast
    def test_clear_annotations_by_kind(self) -> None:
        g = CodeGraph()
        g.add_annotation(
            "a",
            Annotation(
                kind=AnnotationKind.ASSUMPTION,
                description="assume",
                source="test",
            ),
        )
        g.add_annotation(
            "a",
            Annotation(
                kind=AnnotationKind.INVARIANT,
                description="invariant",
                source="test",
            ),
        )
        g.clear_annotations("a", AnnotationKind.ASSUMPTION)
        assert len(g.annotations["a"]) == 1
        assert g.annotations["a"][0].kind == AnnotationKind.INVARIANT

    def test_clear_annotations_nonexistent_node(self) -> None:
        g = CodeGraph()
        g.clear_annotations("nonexistent")  # Should not raise

    def test_clear_annotations_removes_empty_list(self) -> None:
        g = CodeGraph()
        g.add_annotation(
            "a",
            Annotation(
                kind=AnnotationKind.ASSUMPTION,
                description="test",
                source="test",
            ),
        )
        g.clear_annotations("a", AnnotationKind.ASSUMPTION)
        assert "a" not in g.annotations

    def test_merge(self) -> None:
        g1 = CodeGraph(
            nodes={"a": _make_unit("a", "a")},
            edges=[],
            dependencies=["foo"],
        )
        g2 = CodeGraph(
            nodes={"b": _make_unit("b", "b")},
            edges=[],
            dependencies=["foo", "bar"],
        )
        g1.merge(g2)
        assert len(g1.nodes) == 2
        assert "bar" in g1.dependencies
        assert g1.dependencies.count("foo") == 1


@pytest.mark.mutation_fast
def test_entrypoint_evidence_preserves_occurrences_across_merge() -> None:
    first = EntrypointEvidence("handler", "reference", "callback", _make_location())
    second = replace(first, location=_make_location(start_line=11, end_line=11))
    assert first.id != second.id
    graph = CodeGraph()
    graph.add_entrypoint_evidence(first)
    other = CodeGraph()
    other.add_entrypoint_evidence(first)
    other.add_entrypoint_evidence(second)
    graph.merge(other)
    assert list(graph.entrypoint_evidence.values()) == [first, second]
    assert not graph.entrypoints
    with pytest.raises(ValueError, match="node ID"):
        replace(first, node_id=None)


@pytest.mark.mutation_fast
def test_merged_source_policies_retain_each_selection_and_do_not_alias() -> None:
    from trailmark.models.graph import source_manifests

    graph = CodeGraph(source_policy={"roots": [{"name": "one"}]})
    other = CodeGraph(source_policy={"roots": [{"name": "two"}]})
    graph.merge(other)
    assert source_manifests(graph) == [{"roots": [{"name": "one"}]}, {"roots": [{"name": "two"}]}]
    other.source_policy.clear()
    assert len(source_manifests(graph)) == 2


@pytest.mark.mutation_fast
def test_exception_evidence_is_immutable_and_survives_graph_merge() -> None:
    event = ExceptionEvent(
        ExceptionEventKind.RAISE,
        _make_location(),
        "raise_statement",
        expression="value",
    )
    with pytest.raises(AttributeError):
        event.expression = "changed"  # ty: ignore[invalid-assignment]
    unit = replace(_make_unit(), exception_events=(event,))
    graph = CodeGraph()
    graph.merge(CodeGraph(nodes={unit.id: unit}))
    assert graph.exception_events(unit.id) == (event,)
    assert graph.exception_events("missing") == ()
    assert graph.exception_events(unit.id)[0].types == ()
