"""Literal FunC names must survive local and cross-file call resolution."""

from pathlib import Path

import pytest

from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine


@pytest.mark.mutation_fast
def test_full_identifier_and_bare_suffix_have_distinct_call_sites(tmp_path: Path) -> None:
    path = tmp_path / "sample.fc"
    path.write_text(
        "int op::item() { return 1; }\n"
        "int item() { return 2; }\n"
        "int run() { return item() + op::item(); }\n"
        "int apply(int -> int op::item, int x) { return op::item(x); }\n"
    )
    graph = parse_file(str(path), "func", strict=True)
    engine = QueryEngine.from_graph(graph)
    bare, qualified = engine.call_sites("sample:run")
    assert bare["bindings"] == [{"target_id": "sample:item", "confidence": "certain"}]
    assert qualified["syntax"] == "op::item()"
    assert qualified["bindings"] == [{"target_id": "sample:op::item", "confidence": "certain"}]
    (shadow,) = engine.call_sites("sample:apply")
    assert shadow["bindings"][0]["target_id"].startswith("proxy.")


@pytest.mark.mutation_fast
@pytest.mark.parametrize("copies", [0, 1, 2])
def test_qualified_cross_file_lookup_requires_unique_complete_name(
    tmp_path: Path, copies: int
) -> None:
    (tmp_path / "use.fc").write_text(
        "int item() { return 2; }\nint run() { return op::item(); }\n"
        "slice read(cell c) { return c.begin_parse(); }\n"
    )
    for i in range(copies):
        (tmp_path / f"defs{i}.fc").write_text('int op::item() asm "1 PUSHINT";\n')
    graph = parse_directory(str(tmp_path), "func", strict=True)
    engine = QueryEngine.from_graph(graph)
    (site,) = engine.call_sites("use:run")
    if copies == 1:
        assert site["bindings"] == [{"target_id": "defs0:op::item", "confidence": "inferred"}]
    else:
        binding = site["bindings"][0]
        assert binding["target_id"].startswith("proxy.")
        assert "op::item" in binding["target_id"]
        if copies == 2:
            assert binding["confidence"] == "uncertain"
    (external,) = engine.call_sites("use:read")
    assert external["bindings"][0]["target_id"].startswith("proxy.")


@pytest.mark.parametrize("copies", [0, 1, 2])
def test_specialized_qualified_method_precedes_a_bare_fallback(tmp_path: Path, copies: int) -> None:
    (tmp_path / "use.fc").write_text(
        "int op::item(int x) { return x; }\nint run(int x) { return x.op::item(); }\n"
    )
    for i in range(copies):
        (tmp_path / f"defs{i}.fc").write_text("int .op::item(int x) { return x + 1; }\n")
    graph = parse_directory(str(tmp_path), "func", strict=True)
    (site,) = QueryEngine.from_graph(graph).call_sites("use:run")
    binding = site["bindings"][0]
    if copies == 2:
        assert binding["target_id"].startswith("proxy.")
        assert binding["confidence"] == "uncertain"
    else:
        assert binding["target_id"] == ("defs0:.op::item" if copies else "use:op::item")
