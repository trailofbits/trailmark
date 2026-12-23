"""Move specs resolve only to unique declarations in the same module body."""

from pathlib import Path

import pytest

from trailmark.models import Annotation, AnnotationKind, SourceLocation
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def test_move_spec_can_precede_its_function(tmp_path: Path) -> None:
    path = tmp_path / "sample.move"
    path.write_text("""\
module std::test {
    spec run {
        requires x > 0;
        ensures result ==
            model(x);
        aborts_if x == 0;
    }
    public fun run(x: u64): u64 { body(x) }
}
""")
    graph = parse_file(str(path), "move", strict=True)
    assert graph.annotations == {
        "sample:std::test:run": [
            Annotation(
                AnnotationKind.PRECONDITION,
                "requires x > 0;",
                "parser:move",
                location=SourceLocation(str(path), 3, 3, 8, 23),
            ),
            Annotation(
                AnnotationKind.POSTCONDITION,
                "ensures result ==\n            model(x);",
                "parser:move",
                location=SourceLocation(str(path), 4, 5, 8, 21),
            ),
            Annotation(
                AnnotationKind.EXCEPTIONAL_CONDITION,
                "aborts_if x == 0;",
                "parser:move",
                location=SourceLocation(str(path), 6, 6, 8, 25),
                keyword="aborts_if",
            ),
        ]
    }
    engine = QueryEngine.from_graph(graph)
    assert [site["syntax"] for site in engine.call_sites("sample:std::test:run")] == ["body(x)"]


def test_move_specs_are_local_to_the_declaring_module(tmp_path: Path) -> None:
    (tmp_path / "other.move").write_text("module std::other { public fun read(): u64 { 1 } }")
    (tmp_path / "sample.move").write_text("""\
module std::caller {
    use std::other::read;
    spec read { requires false; }
}
module std::test {
    native public fun read(): u64;
    spec read { requires true; }
    spec read { ensures result == 1; }
}
""")
    graph = parse_directory(str(tmp_path), "move", strict=True)
    assert {key: [a.description for a in items] for key, items in graph.annotations.items()} == {
        "sample:std::test:read": ["requires true;", "ensures result == 1;"]
    }


def test_move_rejects_misplaced_clauses_schemas_and_ambiguous_specs(tmp_path: Path) -> None:
    path = tmp_path / "sample.move"
    path.write_text("""\
module std::test {
    fun run() { spec { requires false; ensures true; }; }
    spec module { requires true; ensures true; }
    spec schema Ignored { requires true; ensures true; }
    spec run { requires module true; assert true; assume true; decreases 1; aborts_if false; }
    spec fun aux(): bool { true }
    spec aux { ensures true; }
    struct Box {}
    spec Box { ensures false; }
    fun repeated() {}
    fun repeated() {}
    spec repeated { requires true; }
    fun Both() {}
    struct Both {}
    spec Both { ensures false; }
    // spec run { requires false; }
}
""")
    graph = parse_file(str(path), "move", strict=True)
    assert "sample:std::test:run" in graph.nodes
    assert {k: [a.description for a in v] for k, v in graph.annotations.items()} == {
        "sample:std::test:run": ["aborts_if false;"]
    }


@pytest.mark.parametrize("declaration", ["struct run {}", "fun run() {}"])
def test_move_repeated_module_cannot_reassign_a_contract(tmp_path: Path, declaration: str) -> None:
    path = tmp_path / "sample.move"
    path.write_text(
        "module std::test { fun run() {} spec run { requires true; } }\n"
        f"module std::test {{ {declaration} }}\n"
    )
    graph = parse_file(str(path), "move")
    assert not graph.annotations


@pytest.mark.parametrize(
    "spec",
    [
        "spec run(x: u64) { ensures true; }",
        "spec fun run { ensures true; }",
        "spec run { requires; }",
    ],
)
def test_move_does_not_guess_through_a_malformed_spec(tmp_path: Path, spec: str) -> None:
    path = tmp_path / "sample.move"
    path.write_text(f"module std::test {{ fun run(x: u64) {{}} {spec} }}")
    graph = parse_file(str(path), "move")
    assert "sample:std::test:run" in graph.nodes
    assert not graph.annotations
