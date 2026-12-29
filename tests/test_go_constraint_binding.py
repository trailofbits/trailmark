"""Go predeclared names can denote other types at a parameter declaration."""

from pathlib import Path

import pytest

from trailmark.models import ArgumentRef, ConstraintEvidence, ConstraintLiteral, ConstraintPredicate
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast

_SOURCE = """package sample
func target(value, other int, exact uint64) int { return value }
func caller() int { return target(16777217, 1, 9) }
"""


@pytest.mark.parametrize(
    ("declaration", "separate"),
    [
        ("", False),
        ("type int float32", False),
        ("type int = float32", False),
        ("type int float32", True),
        ("type (\n int = float32\n)", True),
    ],
)
def test_shadowed_go_type_needs_identity_only_for_affected_slots(
    tmp_path: Path, declaration: str, separate: bool
) -> None:
    path = tmp_path / "app.go"
    if separate:
        path.write_text(_SOURCE)
        (tmp_path / "types.go").write_text(f"package sample\n{declaration}\n")
        graph = parse_directory(str(tmp_path), "go", strict=True)
    else:
        path.write_text(_SOURCE + declaration + "\n")
        graph = parse_file(str(path), "go", strict=True)
    engine = QueryEngine.from_graph(graph)
    (site,) = engine.call_sites("app:caller")
    assert site["bindings"] == [{"target_id": "app:target", "confidence": "certain"}]
    assert site["syntax"] == "target(16777217, 1, 9)"
    occurrence = graph.call_sites[site["id"]]
    for index, value in enumerate((16777217, 1, 9)):
        operand = occurrence.arguments[index]
        assert operand.expression == str(value)
        assert engine.annotate_constraint(
            occurrence.caller_id,
            occurrence.id,
            ConstraintPredicate(
                ArgumentRef(index), "equals", (ConstraintLiteral("integer", value),)
            ),
            semantics="go:source-constants",
            evidence=(ConstraintEvidence(operand.location, occurrence.source_sha256),),
            reviewed=True,
        )
    engine = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    for index, value in enumerate((16777217, 1, 9)):
        assumptions = ("complete_callers",)
        result = engine.constraint_summary("app:target", index, assumptions=assumptions)
        if declaration and index != 2:
            assert result["status"] == "unknown"
            assert result["gaps"] == (
                "parameter_binding_unknown",
                "parameter_value_conversion_unknown",
            )
            identity = f"identity_parameter_value:{occurrence.id}:{index}"
            assert result["unblock"] == (
                f"argument_mapping:{occurrence.id}:{index}={index}",
                identity,
            )
            if index == 0:
                # float32 rounds 16777217 down to 16777216. An identity claim is false here.
                continue
            result = engine.constraint_summary(
                "app:target", index, assumptions=(*assumptions, identity)
            )
        assert result["status"] == "conditional"
        assert result["gaps"] == ()
        assert result["predicate"]["subject"]["parameter"] == index
        assert result["predicate"]["values"][0]["value"] == value
    slots = graph.parameter_bindings["app:target"]
    assert [s.value_preserving for s in slots] == [not declaration, not declaration, True]
    assert [s.kind for s in slots] == ["positional_only"] * 3


def test_sibling_alias_invalidates_only_an_affected_signature(tmp_path: Path) -> None:
    (tmp_path / "app.go").write_text(_SOURCE)
    sibling = tmp_path / "types.go"
    sibling.write_text("package sample\ntype unrelated = float32\n")
    graph = parse_directory(str(tmp_path), "go", strict=True)
    engine = QueryEngine.from_graph(graph)
    (site,) = graph.call_sites.values()
    assert engine.annotate_constraint(
        site.caller_id,
        site.id,
        ConstraintPredicate(ArgumentRef(0), "equals", (ConstraintLiteral("integer", 16777217),)),
        semantics="go:source-constants",
        evidence=(ConstraintEvidence(site.arguments[0].location, site.source_sha256),),
    )
    claims = engine.export_claims()
    for name, reasons in (("other", ()), ("int", ("signature_changed",))):
        sibling.write_text(f"package /* package name follows */ sample\ntype {name} = float32\n")
        updated = QueryEngine.from_directory(str(tmp_path), language="go")
        assert updated.call_sites("app:caller") == engine.call_sites("app:caller")
        assert updated.import_claims(claims)["imported"] == 1
        (claim,) = updated.constraints_of("app:caller")
        assert claim["active"] is (not reasons)
        assert claim["stale_reasons"] == reasons


def test_go_shadowing_stays_in_its_package_and_directory(tmp_path: Path) -> None:
    (tmp_path / "app.go").write_text(_SOURCE)
    (tmp_path / "app_test.go").write_text("package sample_test\ntype int float32\n")
    nested = tmp_path / "other"
    nested.mkdir()
    (nested / "other.go").write_text(_SOURCE + "type int = float32\n")
    graph = parse_directory(str(tmp_path), "go", strict=True)
    assert [s.value_preserving for s in graph.parameter_bindings["app:target"]] == [True] * 3
    assert [s.value_preserving for s in graph.parameter_bindings["other.other:target"]] == [
        False,
        False,
        True,
    ]


def test_go_lexical_type_parameters_and_local_aliases(tmp_path: Path) -> None:
    path = tmp_path / "app.go"
    path.write_text("""package sample
func plain(value int, flag bool) {}
func generic[int ~float32](value int, flag bool) {}
type Box[T any] struct{}
func (b *Box[int]) set(value int, flag bool) {}
func maker(first bool) any {
    if first {
        type int = float32
        return func(value int, flag bool) {}
    }
    return func(value int, flag bool) {}
}
""")
    graph = parse_file(str(path), "go", strict=True)
    profiles = {
        name: [slot.value_preserving for slot in slots]
        for name, slots in graph.parameter_bindings.items()
    }
    assert profiles["app:plain"] == [True, True]
    assert profiles["app:generic"] == [False, True]
    assert profiles["app:Box.set"] == [False, True]
    assert profiles["app:maker.$lambda@9_15"] == [False, True]
    assert profiles["app:maker.$lambda@11_11"] == [True, True]
