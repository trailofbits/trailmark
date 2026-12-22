"""Guard evidence for local and explicitly imported Solidity library calls."""

from pathlib import Path

import pytest

from trailmark.models import EdgeKind, NodeKind
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine

_LIB = """\
library Sizes {
    function size(uint) internal pure returns (uint) { return 1; }
    function size(uint x, uint y) public pure returns (uint) { return x + y; }
    function size() private pure returns (uint) { return 0; }
    function read() internal pure returns (uint) { return size(); }
}
library Decoy { function size(uint) internal pure returns (uint) { return 2; } }
"""


@pytest.mark.mutation_fast
@pytest.mark.parametrize("language", ["solidity", "auto"])
def test_solidity_library_calls_use_import_path_and_preserve_operands(
    tmp_path: Path, language: str
) -> None:
    (tmp_path / "lib").mkdir()
    (tmp_path / "app").mkdir()
    (tmp_path / "lib/Sizes.sol").write_text(_LIB)
    (tmp_path / "Sizes.sol").write_text(_LIB)
    (tmp_path / "app/Use.sol").write_text(
        'import {Decoy, Sizes /* comment */ as L} from "../lib/Sizes.sol";\n'
        "contract Use {\n"
        "    function run(uint a) public pure returns (uint) {\n"
        "        return a * L.size(a) + L.size(a, 2);\n"
        "    }\n"
        "}\n"
    )
    graph = parse_directory(str(tmp_path), language, strict=True)
    query = QueryEngine.from_graph(graph)
    sites = query.call_sites("app.Use:Use.run")
    assert [s["syntax"] for s in sites] == ["L.size(a)", "L.size(a, 2)"]
    assert [s["receiver"]["expression"] for s in sites] == ["L", "L"]
    assert [s["bindings"][0]["target_id"] for s in sites] == [
        "lib.Sizes:Sizes.size@2_4",
        "lib.Sizes:Sizes.size@3_4",
    ]
    assert [a["expression"] for a in sites[1]["arguments"]] == ["a", "2"]
    assert all(s["bindings"][0]["confidence"] == "inferred" for s in sites)
    assert query.call_sites("lib.Sizes:Sizes.read")[0]["bindings"][0]["target_id"] == (
        "lib.Sizes:Sizes.size@4_4"
    )


def test_solidity_local_library_checks_visibility_arity_and_same_arity_overloads(
    tmp_path: Path,
) -> None:
    path = tmp_path / "Local.sol"
    path.write_text(
        _LIB + "library Choice {\n"
        "    function choose(uint x) internal {}\n"
        "    function choose(bool x) internal {}\n"
        "}\n"
        "contract Use { function run() public { Sizes.size(1); Sizes.size(); "
        "Sizes.size(1, 2, 3); Choice.choose(true); Sizes.size({x:1, y:2}); } }\n"
    )
    graph = parse_file(str(path))
    sites = QueryEngine.from_graph(graph).call_sites("Local:Use.run")
    assert len(sites) == 5
    assert sites[0]["bindings"][0]["target_id"] == "Local:Sizes.size@2_4"
    for site in sites[1:]:
        assert graph.nodes[site["bindings"][0]["target_id"]].kind == NodeKind.PROXY


@pytest.mark.parametrize(
    ("extra", "body"),
    [
        ("", "function run(Decoy L) public { L.size(1); }"),
        ("", "function run() public { Decoy L; L.size(1); }"),
        ("", "function run() public { L.size(1); } Decoy L;"),
        ("", "function run() public { x.L.size(1); (x + L).size(1); }"),
        ('import {Sizes as L} from "./missing.sol";', "function run() public { L.size(1); }"),
        ('import {Decoy as L} from "./Lib.sol";', "function run() public { L.size(1); }"),
        ('import * as L from "./Lib.sol";', "function run() public { L.size(1); }"),
    ],
)
def test_solidity_library_alias_conflicts_and_value_receivers(
    tmp_path: Path, extra: str, body: str
) -> None:
    (tmp_path / "Lib.sol").write_text(_LIB)
    (tmp_path / "Use.sol").write_text(
        'import {Sizes as L} from "./Lib.sol";\n' + extra + "\ncontract Use { " + body + " }\n"
    )
    graph = parse_directory(str(tmp_path), "solidity", strict=True)
    calls = [
        edge
        for edge in graph.edges
        if edge.kind == EdgeKind.CALLS and edge.source_id == "Use:Use.run"
    ]
    assert calls
    assert all(graph.nodes[edge.target_id].kind == NodeKind.PROXY for edge in calls)


@pytest.mark.parametrize(
    "scope",
    ["{ Other L = o; L.size(1); }", "for (Other L = o; true; ) { L.size(1); break; }"],
)
def test_solidity_library_shadows_end_at_their_scope(tmp_path: Path, scope: str) -> None:
    (tmp_path / "Lib.sol").write_text(_LIB)
    (tmp_path / "Use.sol").write_text(
        'import {Sizes as L} from "./Lib.sol";\n'
        "interface Other { function size(uint x) external returns(uint); }\n"
        "contract Use {\n"
        "  constructor(Other L) { L.size(0); }\n"
        "  function run(Other o) public { " + scope + " L.size(2); }\n"
        "}\n"
    )
    graph = parse_directory(str(tmp_path), "solidity", strict=True)
    sites = QueryEngine.from_graph(graph).call_sites("Use:Use.run")
    assert [s["syntax"] for s in sites] == ["L.size(1)", "L.size(2)"]
    assert graph.nodes[sites[0]["bindings"][0]["target_id"]].kind == NodeKind.PROXY
    assert sites[1]["bindings"][0]["target_id"] == "Lib:Sizes.size@2_4"
    assert (
        sum(e.target_id == "Lib:Sizes.size@2_4" and e.kind == EdgeKind.CALLS for e in graph.edges)
        == 1
    )


def test_solidity_external_overloads_and_expression_prefixes(tmp_path: Path) -> None:
    path = tmp_path / "Logic.sol"
    path.write_text(
        "library L {\n"
        "  function flag(uint x) external pure returns (bool) { return true; }\n"
        "  function flag(uint x, uint y) external pure returns (bool) { return false; }\n"
        "  function invoke() internal pure returns (bool) { return flag(1); }\n"
        "}\n"
        "contract Logic { function run(bool b, Other o) public {\n"
        "    bool x = !L.flag(1); bool y = b ? L.flag(2) : L.flag(3);\n"
        "    (b ? o : o).flag(4); } }\n"
    )
    graph = parse_file(str(path), strict=True)
    query = QueryEngine.from_graph(graph)
    sites = query.call_sites("Logic:Logic.run")
    assert [s["syntax"] for s in sites] == [
        "L.flag(1)",
        "L.flag(2)",
        "L.flag(3)",
        "(b ? o : o).flag(4)",
    ]
    assert all(s["bindings"][0]["target_id"] == "Logic:L.flag@2_2" for s in sites[:3])
    assert graph.nodes[sites[-1]["bindings"][0]["target_id"]].kind == NodeKind.PROXY
    bare = query.call_sites("Logic:L.invoke")[0]
    assert graph.nodes[bare["bindings"][0]["target_id"]].kind == NodeKind.PROXY
