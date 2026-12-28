"""A qualified Miden call needs an inspected package, public modules and a procedure."""

from pathlib import Path

import pytest

from tests.parse_work import count_work
from trailmark.models import EdgeKind, NodeKind
from trailmark.parse import parse_directory
from trailmark.query.api import QueryEngine


def _write_package(tmp_path: Path) -> Path:
    root = tmp_path / "tools/asm"
    (root / "collection").mkdir(parents=True)
    (root / "mod.masm").write_text("pub mod collection\npub mod word\n")
    (root / "collection/mod.masm").write_text("pub mod sorted\n")
    (root / "collection/sorted.masm").write_text(
        "use example::tools::word\n"
        "pub proc run(a: ptr<word>, b: ptr<Item>,) -> (ptr<word>, ptr<Item>)\n"
        "    exec.word::check\n"
        "    call.word::check\n"
        "    procref.word::check\n"
        "    syscall.word::check\n"
        "end\n"
    )
    (root / "word.masm").write_text("pub proc check\n    adv_pushw u32assertw\nend\n")
    (tmp_path / "decoy.masm").write_text("pub proc check\n    nop\nend\n")
    return root


@pytest.mark.mutation_fast
def test_module_cannot_declare_itself_as_a_child(tmp_path: Path) -> None:
    # Check the parent relation before any qualified call needs to walk it.
    (tmp_path / "mod.masm").write_text("pub mod mod\n")
    graph = parse_directory(str(tmp_path), "masm", strict=True)
    assert "mod" in graph.nodes
    assert not any(edge.kind == EdgeKind.IMPORTS for edge in graph.edges)


@pytest.mark.mutation_fast
@pytest.mark.parametrize("language", ["masm", "auto"])
def test_masm_public_module_path(tmp_path: Path, language: str) -> None:
    _write_package(tmp_path)
    graph = parse_directory(str(tmp_path), language=language, strict=True)
    assert {(e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.IMPORTS} == {
        ("tools.asm.mod", "tools.asm.word"),
        ("tools.asm.mod", "tools.asm.collection.mod"),
        ("tools.asm.collection.mod", "tools.asm.collection.sorted"),
    }
    query = QueryEngine.from_graph(graph)
    sites = query.call_sites("tools.asm.collection.sorted:run")
    assert [s["syntax"] for s in sites] == [
        "exec.word::check",
        "call.word::check",
        "syscall.word::check",
    ]
    for site in sites[:2]:
        assert site["bindings"] == [{"target_id": "tools.asm.word:check", "confidence": "inferred"}]
    assert graph.nodes[sites[2]["bindings"][0]["target_id"]].kind == NodeKind.PROXY


@pytest.mark.parametrize(
    ("file", "before", "after"),
    [
        ("word.masm", "pub proc check", "proc check"),
        ("word.masm", "pub proc check", "pub proc check nop end\npub proc check"),
        ("mod.masm", "pub mod word", "mod word"),
        ("mod.masm", "pub mod word", "pub mod word\npub mod word"),
        ("mod.masm", "pub mod word", "pub mod mod"),
        ("collection/mod.masm", "pub mod sorted", "pub mod sibling"),
        ("collection/sorted.masm", "use example::tools::word", ""),
        ("collection/sorted.masm", "example::tools::word", "external::word"),
        (
            "collection/sorted.masm",
            "use example::tools::word",
            "use example::tools::word\nuse other::word",
        ),
    ],
)
def test_masm_unproved_qualified_calls_stay_unresolved(
    tmp_path: Path, file: str, before: str, after: str
) -> None:
    path = _write_package(tmp_path) / file
    path.write_text(path.read_text().replace(before, after))
    graph, _ = count_work(
        lambda: parse_directory(str(tmp_path), "masm", strict=True), max_work=100_000
    )
    calls = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert len(calls) == 3
    assert all(graph.nodes[e.target_id].kind == NodeKind.PROXY for e in calls)


def test_masm_rejects_competing_package_prefixes_and_bare_private_calls(tmp_path: Path) -> None:
    local = _write_package(tmp_path / "local")
    _write_package(tmp_path / "example")
    (local / "collection/sorted.masm").write_text(
        "use example::tools::word\n"
        "pub proc run\n    exec.word::check\n    exec.private_helper\nend\n"
    )
    (local / "hidden.masm").write_text("proc private_helper nop end\n")
    graph = parse_directory(str(tmp_path), "masm", strict=True)
    sites = QueryEngine.from_graph(graph).call_sites("local.tools.asm.collection.sorted:run")
    assert len(sites) == 2
    assert all(graph.nodes[s["bindings"][0]["target_id"]].kind == NodeKind.PROXY for s in sites)
