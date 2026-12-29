"""Publication and generated ABI evidence stays anchored to real declarations."""

from pathlib import Path

import pytest

from trailmark.analysis.entrypoint_candidates import discover_entrypoint_candidates
from trailmark.analysis.entrypoints import detect_entrypoints
from trailmark.models import EdgeKind, NodeKind
from trailmark.parse import parse_directory
from trailmark.query.api import QueryEngine
from trailmark.source_policy import SourcePolicy, SourceRoot

pytestmark = pytest.mark.mutation_fast


def test_sui_init_owns_calls_without_becoming_an_entry_function(tmp_path: Path) -> None:
    path = tmp_path / "app.move"
    source = """module app::state {
    fun touch() {}
    fun init(ctx: &mut TxContext) { touch(); }
}
"""
    path.write_text(source.replace("fun init", "fun helper"))
    before = QueryEngine.from_directory(str(tmp_path), "move", strict=True)
    assert not before.entrypoint_evidence()
    assert before.paths_between("helper", "touch")
    path.write_text(source)
    engine = QueryEngine.from_directory(str(tmp_path), "move", strict=True)
    (fact,) = engine.entrypoint_candidates()
    assert fact["node_id"] == "app:app::state:init"
    assert fact["symbol"] == "app::state::init"
    assert fact["rule"] == "sui.init"
    assert fact["basis"] == "language"
    assert fact["binding"] == "resolved"
    assert fact["details"] == {"context": "&mut TxContext"}
    assert fact["unresolved"] == ["move_dialect", "module_publication", "runtime_activation"]
    assert fact["location"] == {
        "file_path": str(path),
        "start_line": 3,
        "end_line": 3,
        "start_col": 8,
        "end_col": 12,
    }
    assert engine.entrypoint_candidates("init") == [fact]
    assert not engine.attack_surface()
    assert not engine.callers_of("init")
    assert [row["id"] for row in engine.callers_of("touch")] == [fact["node_id"]]
    assert len(engine.diff_against(before)["entrypoint_evidence"]["added"]) == 1
    assert QueryEngine.from_snapshot(engine.to_snapshot()).entrypoint_evidence() == [fact]


@pytest.mark.parametrize(
    "definition",
    [
        "fun init(ctx: &TxContext): () {}",
        "fun init(ctx: &mut sui::tx_context::TxContext) {}",
        "fun init(ctx: &mut 0x002::tx_context::TxContext) {}",
        "fun init(ctx: &tx_context::TxContext) {}",
        "use sui::tx_context as tx; fun init(ctx: &mut tx::TxContext) {}",
        "use sui::tx_context::TxContext as C; fun init(ctx: &mut C) {}",
        "use sui :: tx_context :: TxContext as C; fun init(ctx: & /* note */ mut C) {}",
        "use sui::tx_context::{Self as t, TxContext as C}; fun init(ctx: &C) {}",
        "use sui::tx_context::TxContext; struct STATE has drop {} "
        "fun init(w: STATE, c: &TxContext) {}",
        "fun init(w: Self::STATE, c: &mut TxContext) {} public struct STATE has drop {}",
        "public struct STATE { b: bool } has drop; fun init(w: STATE, c: &mut TxContext) {}",
        "public struct TxContext {} fun init(ctx: &mut sui::tx_context::TxContext) {}",
        "#[allow(unused_variable)] fun init(ctx: &mut TxContext) {}",
        "const STATE: u64 = 1; fun init(ctx: &TxContext) {}",
        "#[test_only] public struct STATE has drop {} fun init(ctx: &TxContext) {}",
        "#[test_only] public struct TxContext has drop {} fun init(ctx: &TxContext) {}",
    ],
)
def test_sui_context_and_optional_local_witness(tmp_path: Path, definition: str) -> None:
    (tmp_path / "app.move").write_text(f"module app::state {{ {definition} }}")
    engine = QueryEngine.from_directory(str(tmp_path), "move", strict=True)
    (fact,) = engine.entrypoint_candidates()
    assert fact["rule"] == "sui.init"
    assert fact["node_id"] == "app:app::state:init"
    if "struct STATE" in definition and "test_only" not in definition:
        assert fact["details"]["one_time_witness"] == "app::state::STATE"
    else:
        assert "one_time_witness" not in fact["details"]
    assert not engine.attack_surface()


@pytest.mark.parametrize(
    "definition",
    [
        "fun init() {}",
        "fun init(ctx: TxContext) {}",
        "fun init(ctx: &mut signer) {}",
        "fun init(ctx: &mut aptos::tx_context::TxContext) {}",
        "use other::tx_context::TxContext; fun init(ctx: &mut TxContext) {}",
        "use other::tx_context; fun init(ctx: &mut tx_context::TxContext) {}",
        "use app::other as sui; fun init(ctx: &mut sui::tx_context::TxContext) {}",
        "use sui::other::TxContext; fun init(ctx: &mut TxContext) {}",
        "public struct TxContext {} fun init(ctx: &mut TxContext) {}",
        "public struct STATE has drop {} fun init(ctx: &mut TxContext) {}",
        "public struct OTHER has drop {} fun init(w: OTHER, ctx: &mut TxContext) {}",
        "public struct STATE has drop {} fun init(w: &STATE, ctx: &mut TxContext) {}",
        "public struct STATE has drop, copy {} fun init(w: STATE, ctx: &mut TxContext) {}",
        "public struct STATE has drop { n: u64 } fun init(w: STATE, ctx: &mut TxContext) {}",
        "fun init(w: STATE, ctx: &mut TxContext) {}",
        "fun init(w: u64, ctx: &mut TxContext) {}",
        "fun init(ctx: &mut TxContext): u64 { 1 }",
        "fun init<T>(ctx: &mut TxContext) {}",
        "public(package) fun init(ctx: &mut TxContext) {}",
        "native fun init(ctx: &mut TxContext);",
        "macro fun init($ctx: &mut TxContext) {}",
        "#[test_only] fun init(ctx: &mut TxContext) {}",
        "#[test] fun init(ctx: &mut TxContext) {}",
        "#[mode(test)] fun init(ctx: &mut TxContext) {}",
        "fun init(ctx: &mut TxContext) {} fun init(ctx: &TxContext) {}",
        "use bad::tx_context::TxContext as T; use sui::tx_context::TxContext as T; "
        "fun init(c: &T) {}",
        "fun init_module(sender: &signer) {}",
    ],
)
def test_ineligible_move_declarations_have_no_sui_evidence(tmp_path: Path, definition: str) -> None:
    (tmp_path / "app.move").write_text(f"module app::state {{ {definition} }}")
    engine = QueryEngine.from_directory(str(tmp_path), "move", strict=True)
    assert not engine.entrypoint_evidence()


def test_sui_hooks_are_module_local_and_separate_from_move_tags(tmp_path: Path) -> None:
    (tmp_path / "app.move").write_text("""module app::ok {
    use sui::tx_context::TxContext as C;
    fun init(ctx: &C) {}
}
module app::other { fun init(ctx: &C) {} }
module app::ordinary { public fun init(ctx: &mut TxContext) {} }
module app::called { entry fun init(ctx: &mut TxContext) {} }
#[test_only]
module app::tests { fun init(ctx: &mut TxContext) {} }
""")
    engine = QueryEngine.from_directory(str(tmp_path), "move", strict=True)
    (fact,) = engine.entrypoint_candidates()
    assert fact["node_id"] == "app:app::ok:init"
    assert {row["node_id"] for row in engine.attack_surface()} == {
        "app:app::ordinary:init",
        "app:app::called:init",
    }
    assert len(engine.entrypoint_evidence()) == 3


def test_public_getter_is_evidence_on_the_field_without_a_generated_method(tmp_path: Path) -> None:
    path = tmp_path / "app.sol"
    source = """contract C {
    uint public counter;
    function read() internal view returns (uint) { return counter; }
}
contract D { uint private counter; }
"""
    path.write_text(source.replace("public", "private"))
    before = QueryEngine.from_directory(str(tmp_path), "solidity", strict=True)
    assert not before.entrypoint_evidence()
    path.write_text(source)
    engine = QueryEngine.from_directory(str(tmp_path), "solidity", strict=True)
    (fact,) = engine.entrypoint_candidates()
    assert fact["node_id"] == "app:C.counter"
    assert fact["symbol"] == "C.counter"
    assert fact["rule"] == "solidity.getter"
    assert fact["basis"] == "declaration"
    assert fact["binding"] == "resolved"
    assert fact["details"] == {"generated": True, "declared_type": "uint", "storage": "persistent"}
    assert fact["unresolved"] == ["getter_abi", "runtime_activation"]
    assert fact["location"] == {
        "file_path": str(path),
        "start_line": 2,
        "end_line": 2,
        "start_col": 9,
        "end_col": 15,
    }
    assert engine.entrypoint_candidates("C.counter") == [fact]
    assert not engine.entrypoint_candidates("D.counter")
    assert not engine.attack_surface()
    assert [row["id"] for row in engine.readers_of("C.counter")] == ["app:C.read"]
    assert not engine.callers_of("C.counter")
    restored = QueryEngine.from_snapshot(engine.to_snapshot())
    assert restored.entrypoint_evidence() == [fact]
    diff = restored.diff_against(before)
    assert len(diff["entrypoint_evidence"]["added"]) == 1
    assert not diff["entrypoint_evidence"]["removed"]
    assert not diff["summary_delta"]
    assert not diff["edges"]["added"] and not diff["edges"]["removed"]


@pytest.mark.parametrize(
    "field",
    [
        "uint[] public items;",
        "uint[2][] public items;",
        "mapping(address user => uint amount) public items;",
        "mapping(uint => mapping(bytes32 => uint[])) public items;",
        "mapping(string => uint) public items;",
        "struct S { uint[] a; mapping(uint=>bool) b; bytes c; } S public items;",
        "struct S { string label; } mapping(address => S) public items;",
        "enum Kind { A, B } Kind public items;",
        "enum Kind { A, B } mapping(Kind => uint) public items;",
        "struct A { uint[] list; } struct S { A a; } S public items;",
        "struct A { uint v; } struct S { A a; A b; } mapping(uint => S[]) public items;",
        "function(uint) external returns (bool) public items;",
    ],
)
def test_public_getter_type_shapes(tmp_path: Path, field: str) -> None:
    (tmp_path / "app.sol").write_text(f"contract C {{ {field} }}")
    engine = QueryEngine.from_directory(str(tmp_path), "solidity", strict=True)
    (fact,) = engine.entrypoint_candidates()
    assert fact["node_id"] == "app:C.items"
    assert fact["rule"] == "solidity.getter"
    assert fact["details"]["generated"] is True
    assert not engine.attack_surface()


@pytest.mark.parametrize(
    "source",
    [
        "contract C { uint items; uint internal total; uint private other; }",
        "contract C { uint /* public */ items; }",
        "contract C { string private text = 'public'; }",
        "contract C { uint external items; }",
        "contract C { uint public private items; }",
        "contract C { uint[0] public items; }",
        "contract C { function() internal public items; }",
        "contract C { function() public items; }",
        "contract C { function() internal[] public items; }",
        "contract C { struct S { uint[] a; } S public items; }",
        "contract C { struct S { uint[2] a; } S public items; }",
        "enum S { A, B } contract C { struct S { uint[] a; } S public items; }",
        "contract C { struct S { mapping(address=>uint) a; } S public items; }",
        "contract C { struct S { uint[] a; } mapping(uint=>S[]) public items; }",
        "contract C { struct S { function() internal f; } S public items; }",
        "contract C { struct A { mapping(uint=>bool) bad; } struct S { A a; } S public items; }",
        "contract C { struct A { A[] kids; } struct S { A a; } S public items; }",
        "contract C { struct A { B b; } struct B { A a; } B public items; }",
        "contract C { Missing public items; }",
        "contract C { mapping(Missing=>uint) public items; }",
        "contract C { uint[] public transient items; }",
        "contract C { uint[] public constant items = [1,2]; }",
        "contract C { uint public items; uint private items; }",
        "interface C { uint public items; }",
        "library C { uint public items; }",
    ],
)
def test_skip_ineligible_and_unverified_getter_types(tmp_path: Path, source: str) -> None:
    (tmp_path / "app.sol").write_text(source)
    engine = QueryEngine.from_directory(str(tmp_path), "solidity", strict=True)
    assert not engine.entrypoint_candidates()


@pytest.mark.parametrize(
    "pragma,coder,tuple_allowed",
    [
        ("pragma abicoder v1;", "v1", False),
        ("pragma solidity ^0.7.5;", "legacy", False),
        ("pragma experimental ABIEncoderV2;", "experimental", True),
        ("pragma abicoder v2;", None, True),
        ("pragma solidity ^0.9.0;", None, True),
    ],
)
def test_nested_getter_observes_abi_coder(
    tmp_path: Path, pragma: str, coder: str | None, tuple_allowed: bool
) -> None:
    (tmp_path / "app.sol").write_text(
        pragma
        + """
contract Shapes {
    struct Item { uint value; }
    struct Pair { Item a; Item b; }
}
contract C {
    struct Item { mapping(address => uint) unsupported; }
    Shapes.Pair public pair;
    Shapes.Item public single;
}
"""
    )
    engine = QueryEngine.from_directory(str(tmp_path), "solidity", strict=True)
    facts = engine.entrypoint_candidates()
    assert {f["symbol"] for f in facts} == (
        {"C.pair", "C.single"} if tuple_allowed else {"C.single"}
    )
    for fact in facts:
        assert fact["details"].get("abi_coder") == coder
        assert ("compiler_version" in fact["unresolved"]) == bool(coder)


def test_imports_and_inheritance_do_not_move_or_manufacture_a_getter(tmp_path: Path) -> None:
    (tmp_path / "base.sol").write_text("""contract Base {
    uint public counter;
    struct Item { uint value; }
}
""")
    (tmp_path / "app.sol").write_text("""import {Base as Parent} from "./base.sol";
contract C is Parent {
    Parent.Item public imported;
    function read() public view returns (uint) { return this.counter(); }
}
""")
    graph = parse_directory(str(tmp_path), "solidity", strict=True)
    discover_entrypoint_candidates(graph)
    (fact,) = graph.entrypoint_evidence.values()
    assert fact.node_id == "base:Base.counter"
    assert fact.location.file_path == str(tmp_path / "base.sol")
    assert graph.nodes["app:C.imported"].kind == NodeKind.STATE_VARIABLE
    assert "app:C.counter" not in graph.nodes
    assert not any(
        e.kind == EdgeKind.CALLS and e.target_id == "base:Base.counter" for e in graph.edges
    )


def test_public_nonpersistent_fields_keep_owner_without_fabricating_storage(tmp_path: Path) -> None:
    (tmp_path / "app.sol").write_text("""contract C {
    uint public constant cap = 3;
    uint public immutable start = 1;
    bool transient public active;
}
library Lib { uint public constant cap = 10; }
""")
    graph = parse_directory(str(tmp_path), "solidity", strict=True)
    assert not graph.entrypoint_evidence
    assert not detect_entrypoints(graph, str(tmp_path))
    facts = QueryEngine.from_graph(graph).entrypoint_candidates()
    assert {(f["source_id"], f["symbol"], f["details"]["storage"]) for f in facts} == {
        ("app:C", "C.cap", "constant"),
        ("app:C", "C.start", "immutable"),
        ("app:C", "C.active", "transient"),
        ("app:Lib", "Lib.cap", "constant"),
    }
    assert all(f["node_id"] is None and f["binding"] == "unresolved" for f in facts)
    assert all("source_target_unavailable" in f["unresolved"] for f in facts)
    assert not any(n.kind == NodeKind.STATE_VARIABLE for n in graph.nodes.values())
    assert {node.kind for node in graph.nodes.values()} == {
        NodeKind.MODULE,
        NodeKind.CONTRACT,
        NodeKind.LIBRARY,
    }
    assert {edge.kind for edge in graph.edges} == {EdgeKind.CONTAINS}


def test_contract_hooks_survive_root_remapping_and_selected_sources(tmp_path: Path) -> None:
    roots = []
    for name in ("one", "two"):
        folder = tmp_path / name
        folder.mkdir()
        roots.append(SourceRoot(str(folder), name))
        visibility = "public" if name == "one" else "internal"
        parameter = "TxContext" if name == "two" else "signer"
        (folder / "values.sol").write_text(f"contract C {{ uint {visibility} counter; }}")
        (folder / "boot.move").write_text(
            f"module app::state {{ fun init(ctx: &{parameter}) {{}} }}"
        )
    policy = SourcePolicy(tuple(roots))
    graph = parse_directory(str(tmp_path), "auto", source_policy=policy)
    assert not graph.entrypoint_evidence
    discover_entrypoint_candidates(graph)
    first = dict(graph.entrypoint_evidence)
    assert {(fact.rule, fact.node_id) for fact in first.values()} == {
        ("solidity.getter", "one::values:C.counter"),
        ("sui.init", "two::boot:app::state:init"),
    }
    assert not detect_entrypoints(graph, str(tmp_path))
    discover_entrypoint_candidates(graph)
    assert graph.entrypoint_evidence == first
    exclude = SourcePolicy(tuple(roots), exclude=("values.sol",))
    selected = QueryEngine.from_directory(str(tmp_path), "auto", source_policy=exclude)
    (fact,) = selected.entrypoint_candidates()
    assert fact["node_id"] == "two::boot:app::state:init"
    disabled = QueryEngine.from_directory(
        str(tmp_path), "auto", source_policy=policy, detect_entrypoints_=False
    )
    assert not disabled.entrypoint_evidence()
