"""Tact calls must follow the source name, receiver type, and declared trait."""

from pathlib import Path

import pytest

from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine


@pytest.mark.mutation_fast
@pytest.mark.parametrize("local", [False, True])
def test_incomplete_global_call_cannot_bind_a_namesake(tmp_path: Path, local: bool) -> None:
    definitions = (
        "extends fun read(self: Int): Int { return self; }\n"
        "fun read(value: Int): Int { return value; }\n"
    )
    if not local:
        (tmp_path / "other.tact").write_text(definitions)
    (tmp_path / "app.tact").write_text(
        (definitions if local else 'import "./other";\n')
        + "fun broken(): Int { return read(1 + ); }\n"
        + "fun run(x: Int): Int { return read(1) + x.read(); }\n"
    )
    graph = parse_directory(str(tmp_path), "tact")
    assert graph.parse_diagnostics
    engine = QueryEngine.from_graph(graph)
    (broken,) = engine.call_sites("app:broken")
    assert broken["syntax"] == "read(1 + )"
    assert "source_parse_errors" in broken["gaps"]
    (binding,) = broken["bindings"]
    assert binding["target_id"].startswith("proxy.")
    assert binding["confidence"] == "uncertain"
    module = "app" if local else "other"
    static, extension = engine.call_sites("app:run")
    assert static["bindings"] == [{"target_id": f"{module}:read_2", "confidence": "inferred"}]
    assert extension["bindings"] == [{"target_id": f"{module}:read", "confidence": "inferred"}]


@pytest.mark.mutation_fast
def test_native_names_and_chained_extension_receiver_types(tmp_path: Path) -> None:
    (tmp_path / "cells.tact").write_text(
        "@name(read_cell) extends native read(self: Cell): Slice;\n"
        "extends fun bits(self: Builder): Int { return 3; }\n"
        "extends fun bits(self: Slice): Int { return 4; }\n"
        "extends fun size(self: Cell): Int { return self.read().bits(); }\n"
    )
    (tmp_path / "use.tact").write_text(
        "@name(current_cell) native current(): Cell;\n"
        "fun run() { let cell: Cell = current(); cell.read().bits(); }\n"
    )
    graph = parse_directory(str(tmp_path), "tact", strict=True)
    assert dict(graph.nodes["cells:read"].attributes)["tact_native_name"] == "read_cell"
    assert dict(graph.nodes["use:current"].attributes)["tact_native_name"] == "current_cell"
    assert "cells:read_cell" not in graph.nodes
    engine = QueryEngine.from_graph(graph)
    sites = {site["syntax"]: site for site in engine.call_sites("use:run")}
    local, inner, outer = sites["current()"], sites["cell.read()"], sites["cell.read().bits()"]
    assert local["bindings"] == [{"target_id": "use:current", "confidence": "certain"}]
    assert inner["bindings"] == [{"target_id": "cells:read", "confidence": "inferred"}]
    assert outer["receiver"]["expression"] == inner["syntax"] == "cell.read()"
    assert outer["bindings"] == [{"target_id": "cells:bits_2", "confidence": "inferred"}]
    assert {s["syntax"]: s["bindings"] for s in engine.call_sites("cells:size")} == {
        "self.read()": inner["bindings"],
        "self.read().bits()": outer["bindings"],
    }


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    "body",
    [
        "other.read();",
        "cell.child.read();",
        "cell.read(1);",
        "read(cell);",
        "if (true) { let cell = other; cell.read(); }",
        "foreach (k, cell in stuff) { cell.read(); }",
        "try { } catch (cell) { cell.read(); }",
        "let Record {source: cell} = other; cell.read();",
        "let Record {cell} = other; cell.read();",
    ],
)
def test_unproven_receivers_cannot_match_an_extension(tmp_path: Path, body: str) -> None:
    path = tmp_path / "sample.tact"
    path.write_text(
        "extends fun read(self: Cell): Slice { return result; }\n"
        f"fun run(cell: Cell, other: Cell?) {{ {body} }}\n"
    )
    graph = parse_file(str(path), "tact", strict=True)
    (site,) = QueryEngine.from_graph(graph).call_sites("sample:run")
    assert site["bindings"][0]["target_id"].startswith("proxy.")


def test_duplicate_extensions_block_the_whole_chain(tmp_path: Path) -> None:
    for name in ("one", "two"):
        (tmp_path / f"{name}.tact").write_text(
            "extends fun read(self: Cell): Slice { return result; }\n"
        )
    with (tmp_path / "one.tact").open("a") as f:
        f.write(
            "extends fun bits(self: Slice): Int { return 3; }\n"
            "fun run(c: Cell) { c.read().bits(); }\n"
        )
    graph = parse_directory(str(tmp_path), "tact", strict=True)
    sites = QueryEngine.from_graph(graph).call_sites("one:run")
    assert len(sites) == 2
    assert all(s["bindings"][0]["target_id"].startswith("proxy.") for s in sites)


@pytest.mark.mutation_fast
def test_static_and_extension_forms_keep_their_distinct_declarations(tmp_path: Path) -> None:
    path = tmp_path / "sample.tact"
    path.write_text(
        "extends fun read(self: Cell): Int { return 3; }\n"
        "fun read(c: Cell): Int { return 4; }\n"
        "fun run(c: Cell) { read(c); c.read(); }\n"
    )
    graph = parse_file(str(path), "tact", strict=True)
    static, extension = QueryEngine.from_graph(graph).call_sites("sample:run")
    assert static["bindings"][0]["target_id"] == "sample:read_2"
    assert extension["bindings"][0]["target_id"] == "sample:read"


@pytest.mark.mutation_fast
def test_inherited_self_calls_follow_only_declared_traits(tmp_path: Path) -> None:
    (tmp_path / "base.tact").write_text("trait Base { virtual fun ping() {} }\n")
    (tmp_path / "app.tact").write_text(
        "trait Middle with Base {}\n"
        "trait Other { fun ping() {} }\n"
        "contract App with Middle { fun run() { self.ping(); } }\n"
        "contract Local with Middle { override fun ping() {} fun run() { self.ping(); } }\n"
    )
    graph = parse_directory(str(tmp_path), "tact", strict=True)
    engine = QueryEngine.from_graph(graph)
    (inherited,) = engine.call_sites("app:App.run")
    (local,) = engine.call_sites("app:Local.run")
    assert inherited["bindings"] == [{"target_id": "base:Base.ping", "confidence": "inferred"}]
    assert local["bindings"] == [{"target_id": "app:Local.ping", "confidence": "certain"}]


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    "traits",
    [
        "trait A { fun ping() {} } trait B { fun ping() {} }",
        "trait A { fun ping() {} }",
        "trait A { abstract fun ping(); } trait B {}",
        "trait A { fun ping(x: Int) {} } trait B {}",
        "trait A { fun ping() {} fun ping() {} } trait B {}",
        "trait A { fun ping() {} } trait B with Cyclic {} trait Cyclic with B {}",
    ],
)
def test_ambiguous_incomplete_or_inapplicable_traits_remain_unresolved(
    tmp_path: Path, traits: str
) -> None:
    path = tmp_path / "sample.tact"
    path.write_text(traits + "\ncontract App with A, B { fun run() { self.ping(); } }\n")
    graph = parse_file(str(path), "tact", strict=True)
    (site,) = QueryEngine.from_graph(graph).call_sites("sample:App.run")
    assert site["bindings"][0]["target_id"].startswith("proxy.")
    assert site["bindings"][0]["confidence"] == "uncertain"
