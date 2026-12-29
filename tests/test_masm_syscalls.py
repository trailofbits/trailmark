"""Miden syscalls address implicit kernel exports, even beside a local namesake."""

from pathlib import Path

import pytest

from trailmark.models import CodeGraph, EdgeConfidence, EdgeKind, NodeKind
from trailmark.parse import parse_directory, parse_file
from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _proxy(graph: CodeGraph, caller: str, name: str) -> str:
    [edge] = [e for e in graph.edges if e.source_id == caller and e.kind == EdgeKind.CALLS]
    assert edge.confidence == EdgeConfidence.INFERRED
    assert dict(edge.attributes) == {
        "opcode": "syscall",
        "binding_blocked": True,
        "raw_target": name,
    }
    target = graph.nodes[edge.target_id]
    assert target.kind == NodeKind.PROXY
    assert target.name == name
    return target.id


@pytest.mark.parametrize("opcode", ["exec", "call"])
def test_changing_one_opcode_retargets_only_its_call(tmp_path: Path, opcode: str) -> None:
    def parse(instruction: str) -> CodeGraph:
        path = tmp_path / "pair.masm"
        path.write_text(
            "pub proc inspect push.1 end\n"
            "proc caller\n"
            f"    {instruction}.inspect\n"
            "end\n"
            "proc steady call.inspect procref.inspect end\n"
        )
        return parse_file(str(path), strict=True)

    before = QueryEngine.from_graph(parse(opcode))
    [local] = before.call_sites("pair:caller")
    assert local["bindings"] == [{"target_id": "pair:inspect", "confidence": "certain"}]

    graph = parse("syscall")
    kernel_id = _proxy(graph, "pair:caller", "::$kernel::inspect")
    after = QueryEngine.from_graph(graph)
    [site] = after.call_sites("pair:caller")
    assert site["syntax"] == "syscall.inspect"
    assert site["location"] == {
        "file_path": str(tmp_path / "pair.masm"),
        "start_line": 3,
        "end_line": 3,
        "start_col": 4,
        "end_col": 19,
    }
    assert site["bindings"] == [{"target_id": kernel_id, "confidence": "inferred"}]
    [steady] = after.call_sites("pair:steady")
    assert steady["bindings"] == local["bindings"]
    assert steady["syntax"] == "call.inspect"
    assert [n["id"] for n in after.callers_of("pair:inspect")] == ["pair:steady"]
    assert [n["id"] for n in after.callers_of(kernel_id)] == ["pair:caller"]
    changes = after.diff_against(before)["edges"]
    for kind, target in [("removed", "pair:inspect"), ("added", kernel_id)]:
        assert [(e["source"], e["target"]) for e in changes[kind]] == [("pair:caller", target)]
    restored = QueryEngine.from_snapshot(after.to_snapshot(), verify_sources=True)
    assert restored.call_sites("pair:caller") == [site]


@pytest.mark.parametrize("language", ["masm", "auto"])
def test_a_filename_or_import_is_not_proof_of_a_kernel_export(
    tmp_path: Path, language: str
) -> None:
    (tmp_path / "$kernel.masm").write_text("pub proc inspect push.1 end\n")
    (tmp_path / "first.masm").write_text("use tools::inspect\nproc caller syscall.inspect end\n")
    (tmp_path / "second.masm").write_text('proc inspect syscall."inspect" end\n')
    graph = parse_directory(str(tmp_path), language=language, strict=True)
    target = _proxy(graph, "first:caller", "::$kernel::inspect")
    assert _proxy(graph, "second:inspect", "::$kernel::inspect") == target
    assert len(QueryEngine.from_graph(graph).callers_of(target)) == 2


@pytest.mark.parametrize(
    ("syntax", "target"),
    [
        ('"inspect"', "::$kernel::inspect"),
        ('"x::y"', '::$kernel::"x::y"'),
        ('"1st"', '::$kernel::"1st"'),
        ('"é"', '::$kernel::"é"'),
        ('"$main"', "::$kernel::$main"),
        ("pkg::inspect", "pkg::inspect"),
        ("::pkg::inspect", "::pkg::inspect"),
    ],
)
def test_a_quoted_symbol_is_one_component(tmp_path: Path, syntax: str, target: str) -> None:
    path = tmp_path / "pair.masm"
    path.write_text(f"proc caller syscall.{syntax} end\n")
    graph = parse_file(str(path), strict=True)
    _proxy(graph, "pair:caller", target)
    [site] = graph.call_sites.values()
    assert site.syntax == f"syscall.{syntax}"
