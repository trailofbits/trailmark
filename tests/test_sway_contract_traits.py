"""Select the right owner for Sway contract methods, regardless of declaration order."""

from pathlib import Path

import pytest

from trailmark.analysis.entrypoints import detect_entrypoints
from trailmark.models.edges import EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind
from trailmark.parse import parse_directory
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _parse(root: Path, source: str) -> CodeGraph:
    (root / "app.sw").write_text("contract;\n" + source + "\n")
    graph = parse_directory(str(root), language="sway", strict=True)
    graph.entrypoints.update(detect_entrypoints(graph, str(root)))
    return graph


@pytest.mark.parametrize("path", ["Example", "::Example"])
@pytest.mark.parametrize("implementation_first", [False, True])
@pytest.mark.parametrize("role", ["abi", "trait", "pub trait"])
def test_contract_method_uses_declaration_role_and_body_location(
    tmp_path: Path, role: str, implementation_first: bool, path: str
) -> None:
    declaration = role + " Example { fn read() -> u64; }"
    implementation = "impl " + path + " for Contract { fn read() -> u64 { helper() } }"
    items = [declaration, implementation]
    if implementation_first:
        items.reverse()
    source = (
        "\n".join(items)
        + """
abi Public { fn run() -> u64; }
impl Public for Contract { fn run() -> u64 { 2 } }
fn helper() -> u64 { 1 }"""
    )
    graph = _parse(tmp_path, source)
    name = "app:Example.read"
    method = graph.nodes[name]
    body_line = 2 if implementation_first else 3
    assert method.kind == NodeKind.METHOD
    assert method.location.start_line == body_line
    assert method.location.start_col == implementation.index("fn read")
    assert dict(method.attributes)["sway_abi"] is (role == "abi")
    assert [
        (e.source_id, e.target_id, e.location.start_line)
        for e in graph.edges
        if e.kind == EdgeKind.CALLS and e.location is not None
    ] == [(name, "app:helper", body_line)]
    engine = QueryEngine.from_graph(graph)
    expected = {"app:Public.run"}
    if role == "abi":
        expected.add(name)
        signature = graph.nodes[name + "#declaration"]
        assert signature.location.start_line == (3 if implementation_first else 2)
        assert signature.location.start_col == declaration.index("fn read")
        assert dict(signature.attributes)["declaration_only"] is True
        assert graph.nodes["app:Example"].kind == NodeKind.INTERFACE
        assert engine.entrypoint_paths_to("app:helper") == [[name, "app:helper"]]
    else:
        assert not engine.entrypoint_paths_to("app:helper")
    assert {row["node_id"] for row in engine.attack_surface()} == expected
    assert [
        (site["node_id"], site["location"]["start_line"])
        for site in engine.entrypoint_evidence()
        if site["reported"] and site["node_id"] != "app:Public.run"
    ] == ([(name, body_line)] if role == "abi" else [])


@pytest.mark.parametrize("prefix", ["", "::"])
def test_contract_trait_specialization_keeps_its_own_name(tmp_path: Path, prefix: str) -> None:
    graph = _parse(
        tmp_path,
        "impl " + prefix + "Read<u64> for Contract { fn read(x: u64) -> u64 { x } }\n"
        "trait Read<T> { fn read(x: T) -> T; }\n"
        "impl Contract { fn direct() -> u64 { 2 } }",
    )
    assert set(graph.entrypoints) == {"app:Contract.direct"}
    assert dict(graph.nodes["app:Read<u64>.read"].attributes)["sway_abi"] is False


@pytest.mark.parametrize(
    ("prefix", "target"),
    [
        ("mod service;", "service::External"),
        ("mod service;\nuse service::External as Api;", "Api"),
    ],
)
def test_qualified_abi_does_not_match_an_unrelated_local_trait(
    tmp_path: Path, prefix: str, target: str
) -> None:
    (tmp_path / "service.sw").write_text("library;\nabi External { fn read() -> u64; }\n")
    graph = _parse(
        tmp_path,
        prefix + "\ntrait External { fn hide(); }\n"
        "impl " + target + " for Contract { fn read() -> u64 { 1 } }",
    )
    method = "app:" + target + ".read"
    assert method in graph.entrypoints
    assert dict(graph.nodes[method].attributes)["sway_abi"] is True
    assert graph.nodes[method].location.file_path == str(tmp_path / "app.sw")


def test_ordinary_impl_and_public_method_preserve_their_roles(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path,
        """struct Data { value: u64 }
trait Read { fn read(self) -> u64; }
impl Read for Data { fn read(self) -> u64 { self.value } }
impl Data { pub fn direct(self) -> u64 { self.value } }
impl Contract { fn direct() -> u64 { 2 } }
abi Other { fn read() -> u64; }""",
    )
    assert set(graph.entrypoints) == {"app:Contract.direct", "app:Data.direct", "app:Other.read"}
    assert dict(graph.nodes["app:Read.read"].attributes)["sway_abi"] is False
    assert dict(graph.nodes["app:Data.direct"].attributes) == {
        "sway_abi": False,
        "sway_public": True,
    }
