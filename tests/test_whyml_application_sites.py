"""Missing callee definitions do not erase explicit program applications."""

from pathlib import Path

import pytest

from trailmark.models.edges import EdgeConfidence, EdgeKind
from trailmark.models.nodes import NodeOrigin
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine


@pytest.mark.mutation_fast
def test_custom_operators_retain_operands_and_proof_context(tmp_path: Path) -> None:
    path = tmp_path / "Lists.mlw"
    path.write_text(
        "module Append\n"
        "let rec function ( ++ ) (x y:int) = if x = 0 then y else (x - 1) ++ y\n"
        "lemma Identity: forall x:int. x ++ 0 = x\n"
        'meta "operation" function (++)\n'
        "end\n"
        "module Uses\nuse Append\n"
        "let combine (a b:int) = a ++ b\n"
        "let prefix (a b:int) = (++) a b\n"
        "let sum (a b:int) = a + b\n"
        "end\n"
    )
    graph = parse_file(str(path), "whyml", strict=True)
    operation = "Lists:Append.(++)"
    assert {(e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.CALLS} == {
        (operation, operation),
        ("Lists:Uses.combine", operation),
        ("Lists:Uses.prefix", operation),
    }
    assert {
        e.source_id
        for e in graph.edges
        if e.kind == EdgeKind.REFERENCES and e.target_id == operation
    } >= {"Lists:Append.Identity", "Lists:Append"}
    engine = QueryEngine.from_graph(graph)
    (site,) = engine.call_sites("Lists:Uses.combine")
    assert site["syntax"] == "a ++ b"
    assert [arg["expression"] for arg in site["arguments"]] == ["a", "b"]


@pytest.mark.mutation_fast
def test_custom_operator_ghost_operand_suppresses_nested_call(tmp_path: Path) -> None:
    path = tmp_path / "Ops.mlw"
    path.write_text(
        "module Ops\nlet value (x:int) = x\n"
        "let (++) (ghost x:int) (y:int) = y\n"
        "let run () = (value 1) ++ (value 2)\nend\n"
    )
    graph = parse_file(str(path), "whyml", strict=True)
    sites = QueryEngine.from_graph(graph).call_sites("Ops:Ops.run")
    assert [s["syntax"] for s in sites] == ["(value 1) ++ (value 2)", "value 2"]


def test_unavailable_callee_and_nested_calls_retain_uncertainty(tmp_path: Path) -> None:
    path = tmp_path / "Program.mlw"
    path.write_text(
        "module Program\nuse external.External\n"
        "let value (x:int):int = x\n"
        "let run () = external (value 1) (value 2)\nend\n"
    )
    graph = parse_file(str(path), "whyml", strict=True)
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert len(calls) == 3
    assert all(e.source_id == "Program:Program.run" for e in calls)
    assert all(e.location and e.location.start_line == 4 for e in calls)
    assert all(e.confidence == EdgeConfidence.UNCERTAIN for e in calls)
    assert sum(graph.nodes[e.target_id].origin == NodeOrigin.PROXY for e in calls) == 1
    engine = QueryEngine.from_graph(graph)
    assert {n["id"] for n in engine.callers_of("Program:Program.value")} == {"Program:Program.run"}


def test_known_runtime_arguments_keep_inferred_confidence(tmp_path: Path) -> None:
    path = tmp_path / "Known.mlw"
    path.write_text("module Known\nlet value (x:int):int = x\nlet run () = value (value 1)\nend\n")
    graph = parse_file(str(path), "whyml", strict=True)
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert len(calls) == 2
    assert all(e.confidence == EdgeConfidence.INFERRED for e in calls)


def test_known_ghost_arguments_block_unknown_and_known_nested_calls(tmp_path: Path) -> None:
    path = tmp_path / "Ghost.mlw"
    path.write_text(
        "module Ghost\nlet value (x:int):int = x\n"
        "let consume (ghost x:int):unit = ()\n"
        "let run () = consume (external (value 0))\nend\n"
    )
    graph = parse_file(str(path), "whyml", strict=True)
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert [(e.source_id, e.target_id) for e in calls] == [
        ("Ghost:Ghost.run", "Ghost:Ghost.consume")
    ]


@pytest.mark.mutation_fast
def test_unknown_contract_and_proof_applications_do_not_become_calls(tmp_path: Path) -> None:
    path = tmp_path / "Proof.mlw"
    path.write_text(
        "module Proof\nlet value (x:int):int = x\n"
        "let run () requires { external (value 0) = 0 } =\n"
        "  assert { external (value 1) = 1 }; ()\nend\n"
    )
    graph = parse_file(str(path), "whyml", strict=True)
    assert not any(e.kind == EdgeKind.CALLS for e in graph.edges)


def test_unavailable_import_does_not_bind_an_unrelated_file(tmp_path: Path) -> None:
    (tmp_path / "Decoy.mlw").write_text("module Decoy\nlet external (x:int):int = x\nend\n")
    (tmp_path / "Use.mlw").write_text(
        "module Use\nuse absent.External\nlet run () = external 0\nend\n"
    )
    graph = parse_directory(str(tmp_path), "whyml", strict=True)
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert len(calls) == 1
    assert graph.nodes[calls[0].target_id].origin == NodeOrigin.PROXY
