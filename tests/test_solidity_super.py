"""Explicit Solidity super calls follow one inspected implementation chain."""

from pathlib import Path

import pytest

from tests.parse_work import count_work
from trailmark.analysis.entrypoints import detect_entrypoints
from trailmark.models import CodeGraph, EdgeConfidence, EdgeKind, NodeKind, SourceLocation
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast

_BASE = """contract Base {
    function calc() internal pure virtual returns(uint) { return 1; }
}
"""
_CHILD = """contract Child is Base {
    function calc() internal pure override returns(uint) { return super.calc()+1; }
    function read() public pure returns(uint) { return calc(); }
}
"""


def _parse(tmp_path: Path, source: str) -> CodeGraph:
    path = tmp_path / "app.sol"
    path.write_text(source)
    graph = parse_file(str(path), strict=True)
    assert not graph.parse_diagnostics
    return graph


def _target(graph: CodeGraph, source: str) -> str:
    (edge,) = [e for e in graph.edges if e.kind == EdgeKind.CALLS and e.source_id == source]
    assert edge.confidence == EdgeConfidence.INFERRED
    assert edge.location is not None
    return edge.target_id


def _uncertain(graph: CodeGraph, source: str, name: str = "super.calc") -> None:
    assert not graph.parse_diagnostics
    (edge,) = [e for e in graph.edges if e.kind == EdgeKind.CALLS and e.source_id == source]
    assert graph.nodes[edge.target_id].kind == NodeKind.PROXY
    assert edge.confidence == EdgeConfidence.UNCERTAIN
    assert dict(edge.attributes)["raw_target"] == name
    (site,) = [site for site in graph.call_sites.values() if site.caller_id == source]
    assert site.location == edge.location and site.execution == "call"


def test_super_uses_the_base_body_and_preserves_entrypoint_path(tmp_path: Path) -> None:
    graph = _parse(tmp_path, "pragma solidity >=0.8.20;\n" + _BASE + _CHILD)
    source = "app:Child.calc"
    target = "app:Base.calc"
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert len(calls) == len(graph.call_sites) == 2
    assert {(e.source_id, e.target_id, e.confidence) for e in calls} == {
        ("app:Child.read", source, EdgeConfidence.CERTAIN),
        (source, target, EdgeConfidence.INFERRED),
    }
    graph.entrypoints.update(detect_entrypoints(graph, str(tmp_path)))
    assert set(graph.entrypoints) == {"app:Child.read"}
    (site,) = [site for site in graph.call_sites.values() if site.caller_id == source]
    assert site.syntax == "super.calc()" and site.execution == "call"
    assert site.receiver and site.receiver.expression == "super" and not site.arguments
    assert site.location == SourceLocation(str(tmp_path / "app.sol"), 6, 6, 66, 78)
    assert next(edge.location for edge in calls if edge.source_id == source) == site.location
    query = QueryEngine.from_snapshot(QueryEngine.from_graph(graph).to_snapshot())
    assert query.entrypoint_paths_to(target) == [["app:Child.read", source, target]]
    assert query.call_sites(source)[0]["bindings"] == [
        {"target_id": target, "confidence": "inferred"}
    ]


@pytest.mark.parametrize("visibility", ["public", "internal"])
def test_super_reaches_the_nearest_implemented_override(tmp_path: Path, visibility: str) -> None:
    root = _BASE.replace("internal", visibility)
    middle = f"""contract Middle is Base {{
    function calc() {visibility} pure virtual override returns(uint) {{ return 2; }}
}}
"""
    child = (
        "contract Child is Middle {"
        " function run() external pure returns(uint) { return super.calc(); } }"
    )
    for declaration, expected in (
        ("contract Middle is Base {}", "app:Base.calc"),
        (middle, "app:Middle.calc"),
    ):
        graph = _parse(tmp_path, root + declaration + child)
        assert _target(graph, "app:Child.run") == expected


def test_super_overload_arity_uses_unnamed_parameters_and_nested_calls(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path,
        """contract Base {
    function calc() internal pure returns(uint) {return 1;}
    function calc(uint) internal pure returns(uint) {return 2;}
}
contract Child is Base {
    function value() internal pure returns(uint) {return 3;}
    function run() public pure returns(bool) {
        return super.calc() < super /* receiver */ . calc(value());
    }
}
""",
    )
    calls = QueryEngine.from_graph(graph).call_sites("app:Child.run")
    assert len(calls) == 3
    assert {site["syntax"]: site["bindings"][0]["target_id"] for site in calls} == {
        "super.calc()": "app:Base.calc@2_4",
        "super /* receiver */ . calc(value())": "app:Base.calc@3_4",
        "value()": "app:Child.value",
    }
    second = next(site for site in calls if "receiver" in site["syntax"])
    assert second["receiver"]["expression"] == "super"
    assert [arg["expression"] for arg in second["arguments"]] == ["value()"]


def test_inherited_overload_and_override_have_different_candidates(tmp_path: Path) -> None:
    base = "contract Base { function calc(uint value) internal virtual {} }"
    child = "contract Child is Middle { function run() public { super.calc(1); } }"
    for method, expected in (
        ("function calc(uint n) internal override {}", "app:Middle.calc"),
        ("function calc(bool n) internal {}", None),
    ):
        graph = _parse(tmp_path, base + f"contract Middle is Base {{ {method} }}" + child)
        if expected is None:
            _uncertain(graph, "app:Child.run")
        else:
            assert _target(graph, "app:Child.run") == expected


def test_private_helper_inside_base_keeps_its_actual_caller(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path,
        """contract Base {
    function helper() private {}
    function calc() internal { helper(); }
}
contract Child is Base {
    function run() public { super.calc(); }
}
""",
    )
    query = QueryEngine.from_graph(graph)
    assert query.paths_between("app:Child.run", "app:Base.helper") == [
        ["app:Child.run", "app:Base.calc", "app:Base.helper"]
    ]
    assert [item["id"] for item in query.callers_of("app:Base.helper")] == ["app:Base.calc"]


@pytest.mark.parametrize(
    ("bases", "declaration", "arguments"),
    [
        ("Missing", "", ""),
        ("Base", "contract Base { function calc() private {} }", ""),
        ("Base", "contract Base { function calc() external {} }", ""),
        ("Base", "abstract contract Base { function calc() internal virtual; }", ""),
        ("Base", "interface Base { function calc() external; }", ""),
        ("Base", "contract Base { modifier calc() { _; } }", ""),
        ("Base", "contract Base { function calc(uint) internal {} }", ""),
        (
            "Base",
            "contract Base { function calc(uint) internal {} function calc(bool) internal {} }",
            "1",
        ),
        ("Base", "contract Base { function calc(uint n) internal {} }", "{n:1}"),
        ("Base", "contract Base is Child { function calc() internal {} }", ""),
        ("Base", "contract Base is Unknown { function calc() internal {} }", ""),
        ("Base, Other", _BASE + "contract Other {}", ""),
        ("Base, Unknown", _BASE, ""),
    ],
)
def test_super_rejects_incomplete_or_ambiguous_implementations(
    tmp_path: Path, bases: str, declaration: str, arguments: str
) -> None:
    source = (
        declaration
        + f"contract Child is {bases} {{ function run() public {{ super.calc({arguments}); }} }}"
        + "function calc() pure {}"
    )
    # A cyclic hierarchy can revisit an otherwise valid implementation indefinitely.
    graph, _ = count_work(lambda: _parse(tmp_path, source), max_work=30_000)
    _uncertain(graph, "app:Child.run")


@pytest.mark.parametrize(
    ("statement", "base_name"),
    [
        ('import "./base.sol";', "Base"),
        ('import {Base} from "./base.sol";', "Base"),
        ('import {Base as Parent} from "./base.sol";', "Parent"),
        ('import * as Parent from "./base.sol";', "Parent.Base"),
        ('import "./base.sol" as Parent;', "Parent.Base"),
    ],
)
def test_base_move_requires_a_selected_source_import(
    tmp_path: Path, statement: str, base_name: str
) -> None:
    graph = _parse(tmp_path, _BASE + _CHILD)
    assert _target(graph, "app:Child.calc") == "app:Base.calc"
    path = tmp_path / "app.sol"
    path.write_text(statement + "\n" + _CHILD.replace("is Base", f"is {base_name}"))
    (tmp_path / "base.sol").write_text(_BASE)
    (tmp_path / "decoy.sol").write_text(_BASE)
    _uncertain(parse_file(str(path), strict=True), "app:Child.calc")
    linked = parse_directory(str(tmp_path), "solidity", strict=True)
    assert not linked.parse_diagnostics
    assert _target(linked, "app:Child.calc") == "base:Base.calc"
    query = QueryEngine.from_graph(linked)
    assert query.paths_between("app:Child.read", "base:Base.calc") == [
        ["app:Child.read", "app:Child.calc", "base:Base.calc"]
    ]
    path.write_text('import "./absent.sol";\n' + _CHILD)
    (tmp_path / "decoy.sol").write_text("function calc() pure {}")
    _uncertain(parse_directory(str(tmp_path), "solidity", strict=True), "app:Child.calc")


@pytest.mark.parametrize(
    "imports",
    [
        "",
        'import "./wrong.sol";',
        'import {Base} from "./base.sol"; import {Base} from "./missing.sol";',
        'import "./base.sol"; import "./wrong.sol";',
    ],
)
def test_unverified_base_does_not_use_a_unique_project_wide_match(
    tmp_path: Path, imports: str
) -> None:
    (tmp_path / "base.sol").write_text(_BASE)
    (tmp_path / "wrong.sol").write_text("contract Other {}")
    (tmp_path / "app.sol").write_text(imports + "\n" + _CHILD)
    graph = parse_directory(str(tmp_path), "solidity", strict=True)
    _uncertain(graph, "app:Child.calc")


def test_multiple_base_descendant_retracts_an_earlier_super_binding(tmp_path: Path) -> None:
    right = _CHILD.replace("Child", "Right").replace("pure override", "pure virtual override")
    left = right.replace("Right", "Left").replace("read()", "other()").replace("+1", "+2")
    path = tmp_path / "base.sol"
    path.write_text(_BASE + left + right)
    graph = parse_directory(str(tmp_path), "solidity", strict=True)
    assert _target(graph, "base:Right.calc") == "base:Base.calc"
    (tmp_path / "final.sol").write_text(
        """import {Left, Right} from "./base.sol";
contract Final is Left, Right {
    function calc() internal pure override(Left, Right) returns(uint) {
        return super.calc() + 3;
    }
}
"""
    )
    graph = parse_directory(str(tmp_path), "solidity", strict=True)
    _uncertain(graph, "base:Right.calc")
    _uncertain(graph, "final:Final.calc")
    (edge,) = [
        e for e in graph.edges if e.kind == EdgeKind.CALLS and e.source_id == "base:Right.read"
    ]
    assert edge.target_id == "base:Right.calc"


def test_this_and_bare_calls_remain_separate_from_super(tmp_path: Path) -> None:
    source = (
        _BASE.replace("internal", "public")
        + """contract Child is Base {
    function calc() public override pure returns(uint) { return super.calc(); }
    function read() external view returns(uint) { return this.calc() + calc(); }
}
"""
    )
    graph = _parse(tmp_path, source)
    query = QueryEngine.from_graph(graph)
    assert _target(graph, "app:Child.calc") == "app:Base.calc"
    calls = {s["syntax"]: s["bindings"][0]["target_id"] for s in query.call_sites("app:Child.read")}
    assert calls["calc()"] == "app:Child.calc"
    assert calls["this.calc()"] != "app:Base.calc"


def test_super_edges_preserve_the_failure_path(tmp_path: Path) -> None:
    graph = _parse(tmp_path, _BASE.replace("return 1;", "revert();") + _CHILD)
    (route,) = QueryEngine.from_graph(graph).error_trace("app:Base.calc")["paths"]
    assert [step["node_id"] for step in route["steps"]] == [
        "app:Base.calc",
        "app:Child.calc",
        "app:Child.read",
    ]
    assert graph.call_sites[route["steps"][1]["call_site_id"]].syntax == "super.calc()"
