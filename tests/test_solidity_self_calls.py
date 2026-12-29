"""An external call through this has a receiver even in its declaring contract."""

from pathlib import Path

import pytest

from trailmark.models import EdgeKind, NodeKind
from trailmark.parse import parse_directory
from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast


@pytest.mark.parametrize("visibility", ["external", "public"])
def test_external_self_call_keeps_the_enclosing_handler(tmp_path: Path, visibility: str) -> None:
    path = tmp_path / "Pair.sol"
    source = f"""contract Pair {{
    function toss() {visibility} pure {{ revert("bad"); }}
    function route() external view {{ this.toss(); }}
    function anchor() external view {{ this.toss(); }}
}}
contract Other {{ function toss() external {{}} }}
function toss() pure {{}}
"""
    for protected in (False, True):
        path.write_text(
            source.replace("this.toss();", "try this.toss() {} catch {}", 1)
            if protected
            else source
        )
        graph = parse_directory(str(tmp_path), language="solidity", strict=True)
        assert not graph.parse_diagnostics
        engine = QueryEngine.from_graph(graph)
        sites = {}
        for owner, line in (("Pair:Pair.route", 3), ("Pair:Pair.anchor", 4)):
            (site,) = engine.call_sites(owner)
            assert site["syntax"] == "this.toss()"
            assert site["receiver"]["expression"] == "this"
            assert site["location"]["start_line"] == line
            assert site["bindings"] == [{"target_id": "Pair:Pair.toss", "confidence": "inferred"}]
            sites[owner] = site["id"]
        trace = engine.error_trace("Pair:Pair.toss")
        assert len(trace["paths"]) == 2
        assert {
            p["steps"][1]["node_id"]: (p["outcome"], p["steps"][1]["call_site_id"])
            for p in trace["paths"]
        } == {
            "Pair:Pair.route": (
                "caught" if protected else "graph_boundary",
                sites["Pair:Pair.route"],
            ),
            "Pair:Pair.anchor": ("graph_boundary", sites["Pair:Pair.anchor"]),
        }
        if protected:
            (caught,) = [p for p in trace["paths"] if p["outcome"] == "caught"]
            assert caught["steps"][-1]["action"] == "catch"
            assert caught["steps"][-1]["node_id"] == "Pair:Pair.route"
        restored = QueryEngine.from_snapshot(engine.to_snapshot())
        assert restored.error_trace("Pair:Pair.toss") == trace


def test_arity_and_receiver_syntax_survive_reordering(tmp_path: Path) -> None:
    path = tmp_path / "Pair.sol"
    methods = [
        "function pick() external pure returns (uint) { return 2; }",
        "function pick(uint) external pure returns (uint) { return 3; }",
    ]
    for order in (methods, list(reversed(methods))):
        path.write_text(
            "contract Pair {\n"
            + "\n".join(order)
            + "\nfunction test() external view returns (bool) {\n"
            "    return this /* name */ . pick() < this.pick(7);\n}\n}\n"
        )
        graph = parse_directory(str(tmp_path), language="solidity", strict=True)
        left, right = QueryEngine.from_graph(graph).call_sites("Pair:Pair.test")
        for position, site in enumerate((left, right)):
            assert site["syntax"] == ("this /* name */ . pick()", "this.pick(7)")[position]
            (binding,) = site["bindings"]
            assert binding["confidence"] == "inferred"
            target = graph.nodes[binding["target_id"]]
            assert target.kind == NodeKind.METHOD
            assert target.location.start_line == order.index(methods[position]) + 2
        assert [a["expression"] for a in right["arguments"]] == ["7"]


@pytest.mark.parametrize(
    ("declaration", "caller"),
    [
        ("function run() internal {}", "function test() external { this.run(); }"),
        ("function run() private {}", "function test() external { this.run(); }"),
        ("function run() external virtual {}", "function test() external { this.run(); }"),
        ("function run() public {}", "constructor() { this.run(); }"),
        ("function run() external {}", "function test(Pair other) external { other.run(); }"),
        ("function run() external {}", "function test(Pair this) external { this.run(); }"),
        ("function run() external {}", "function test() external { Pair this; this.run(); }"),
        ("function run(uint) public {}", "function test() external { this.run(); }"),
        ("function run(uint n) public {}", "function test() external { this.run({n: 2}); }"),
        (
            "function run(uint) public {} function run(bool) external {}",
            "function test() external { this.run(true); }",
        ),
    ],
)
def test_unproven_self_target_stays_unresolved(
    tmp_path: Path, declaration: str, caller: str
) -> None:
    (tmp_path / "Pair.sol").write_text(f"contract Pair {{ {declaration} {caller} }}")
    graph = parse_directory(str(tmp_path), language="solidity", strict=True)
    (edge,) = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert graph.nodes[edge.target_id].kind == NodeKind.PROXY


@pytest.mark.parametrize(
    "source",
    [
        "abstract contract Pair { function run() external virtual; "
        "function route() public { this.run(); } }",
        "contract Base { function run(uint n) external {} } "
        "contract Pair is Base { function run() external {} "
        "function route() public { this.run(); } }",
    ],
)
def test_self_call_requires_a_local_implementation_without_bases(
    tmp_path: Path, source: str
) -> None:
    (tmp_path / "Pair.sol").write_text(source)
    graph = parse_directory(str(tmp_path), language="solidity", strict=True)
    (call,) = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert call.source_id == "Pair:Pair.route"
    assert graph.nodes[call.target_id].kind == NodeKind.PROXY
