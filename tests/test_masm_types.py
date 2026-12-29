"""Declaration types in Miden Assembly describe signatures, independent of stack operands."""

from pathlib import Path

import pytest

from trailmark.analysis.entrypoints import detect_entrypoints
from trailmark.models import (
    CodeGraph,
    EdgeConfidence,
    EdgeKind,
    NodeKind,
    NodeOrigin,
    Parameter,
    TypeRef,
)
from trailmark.parse import parse_directory, parse_file
from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _parse(tmp_path: Path, source: str) -> CodeGraph:
    path = tmp_path / "pair.masm"
    path.write_text(source)
    return parse_file(str(path), strict=True)


def _uses(graph: CodeGraph) -> list[tuple[str, str]]:
    edges = [edge for edge in graph.edges if edge.kind == EdgeKind.TYPE_USES]
    for edge in edges:
        assert edge.confidence == EdgeConfidence.CERTAIN
        assert dict(edge.attributes)["type_name"] == graph.nodes[edge.target_id].name
    return sorted((edge.source_id, edge.target_id) for edge in edges)


def test_signature_change_retargets_one_owner(tmp_path: Path) -> None:
    def build(name: str, prefix: str = "") -> QueryEngine:
        graph = _parse(
            tmp_path,
            prefix
            + "type Alpha = struct { n: felt }\n"
            + f"pub proc route(n: {name}) -> {name} push.1 drop end\n"
            + "pub proc steady(n: Alpha) -> Alpha push.1 drop end\n"
            + "type Bravo = struct { n: felt }\n",
        )
        for typ, line in [("Alpha", 1), ("Bravo", 4)]:
            unit = graph.nodes[f"pair:{typ}"]
            assert unit.kind == NodeKind.STRUCT
            assert unit.origin == NodeOrigin.SOURCE
            assert unit.location.start_line == line + prefix.count("\n")
            assert [
                e.source_id
                for e in graph.edges
                if e.kind == EdgeKind.CONTAINS and e.target_id == unit.id
            ] == ["pair"]
        assert _uses(graph) == [("pair:route", f"pair:{name}"), ("pair:steady", "pair:Alpha")]
        engine = QueryEngine.from_graph(graph)
        for proc, typ in [("route", name), ("steady", "Alpha")]:
            key = f"pair:{proc}"
            assert graph.nodes[key].parameters == (Parameter("n", TypeRef(typ)),)
            assert graph.nodes[key].return_type == TypeRef(typ)
            assert [ref["name"] for ref in engine.type_references(key)] == [typ, typ]
        return engine

    before = build("Alpha")
    after = build("Bravo")
    delta = after.diff_against(before)
    for key, typ in [("removed", "Alpha"), ("added", "Bravo")]:
        assert [(e["source"], e["target"]) for e in delta["edges"][key]] == [
            ("pair:route", f"pair:{typ}")
        ]
    assert [n["id"] for n in delta["nodes"]["modified"]] == ["pair:route"]
    shifted = build("Bravo", "\n\n").diff_against(after)
    assert not any(shifted["nodes"].values())
    assert not any(shifted["edges"].values())


def test_direct_aliases_struct_fields_and_result_labels(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path,
        "pub type Package = struct { label: Alias, extra: Alias, }\n"
        "#! A direct alias.\n"
        "type Alias = Packet\n"
        "type Packet = struct { n: felt }\n"
        "type Label = u8\n"
        "@locals(2)\n"
        "pub proc route(num_locals: ptr<Alias>, n: word,) -> (Label # result\n"
        "    : ptr<ptr<Package>>, felt)\n"
        "    exec.steady\nend\n"
        "@locals(4)\n"
        "proc steady() -> Packet push.1 end\n",
    )
    assert _uses(graph) == [
        ("pair:Alias", "pair:Packet"),
        ("pair:Package", "pair:Alias"),
        ("pair:route", "pair:Alias"),
        ("pair:route", "pair:Package"),
        ("pair:steady", "pair:Packet"),
    ]
    alias = graph.nodes["pair:Alias"]
    assert alias.kind == NodeKind.TYPE
    assert alias.docstring == "A direct alias."
    assert dict(alias.attributes) == {"masm_public": False, "masm_alias": "Packet"}
    assert dict(graph.nodes["pair:Package"].attributes) == {
        "masm_public": True,
        "masm_fields": "label: Alias, extra: Alias",
    }
    route = graph.nodes["pair:route"]
    assert route.parameters == (
        Parameter("num_locals", TypeRef("ptr", generic_args=(TypeRef("Alias"),))),
        Parameter("n", TypeRef("word")),
    )
    assert dict(route.attributes)["masm_num_locals"] == "2"
    assert graph.nodes["pair:steady"].parameters == ()
    assert dict(graph.nodes["pair:steady"].attributes)["masm_num_locals"] == "4"
    pointer = TypeRef("ptr", generic_args=(TypeRef("Package"),))
    assert route.return_type == TypeRef(
        "tuple", generic_args=(TypeRef("ptr", generic_args=(pointer,)), TypeRef("felt"))
    )
    assert list(detect_entrypoints(graph, str(tmp_path))) == [route.id]
    [call] = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert (call.source_id, call.target_id) == (route.id, "pair:steady")
    assert dict(call.attributes)["opcode"] == "exec"
    [site] = graph.call_sites.values()
    assert site.caller_id == route.id
    assert call.location == site.location
    assert (site.location.start_line, site.location.start_col) == (9, 4)
    assert site.syntax == "exec.steady"
    assert site.arguments == ()
    assert "parameter_mapping_unverified" in site.gaps
    assert not graph.parameter_bindings
    engine = QueryEngine.from_graph(graph)
    restored = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    assert restored.type_references(route.id) == engine.type_references(route.id)
    assert not any(restored.diff_against(engine)["edges"].values())


@pytest.mark.parametrize("language", ["masm", "auto"])
def test_a_type_moved_to_another_file_is_no_longer_local(tmp_path: Path, language: str) -> None:
    definition = "pub type Packet = struct { n: felt }\n"
    proc = "pub proc route(p: ptr<Packet>) -> Packet push.1 drop end\n"
    path = tmp_path / "pair.masm"
    other = tmp_path / "other.masm"
    (tmp_path / "decoy.py").write_text("class Packet: pass\n")
    path.write_text(proc + definition)
    other.write_text(definition)
    graph = parse_directory(str(tmp_path), language=language, strict=True)
    assert _uses(graph) == [("pair:route", "pair:Packet")]
    path.write_text(proc)
    graph = parse_directory(str(tmp_path), language=language, strict=True)
    engine = QueryEngine.from_graph(graph)
    assert [r["name"] for r in engine.type_references("pair:route")] == ["ptr", "Packet", "Packet"]
    assert not _uses(graph)


@pytest.mark.parametrize(
    "conflict",
    [
        "type packet = word",
        "mod packet",
        "use other::packet",
        "pub use other::packet",
        'proc "packet" push.1 end',
    ],
)
def test_conflicting_names_cannot_establish_a_type(tmp_path: Path, conflict: str) -> None:
    graph = _parse(
        tmp_path,
        f"{conflict}\ntype packet = felt\nproc route(n: packet) -> packet push.1 end\n",
    )
    assert not _uses(graph)
    if conflict.startswith("proc"):
        assert graph.nodes["pair:packet"].kind == NodeKind.FUNCTION


def test_an_invocation_cannot_target_a_type(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path,
        "pub proc route(n: packet) exec.packet end\ntype packet = felt\n",
    )
    assert _uses(graph) == [("pair:route", "pair:packet")]
    [call] = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert call.source_id == "pair:route"
    assert graph.nodes[call.target_id].kind == NodeKind.PROXY
    assert dict(call.attributes)["raw_target"] == "packet"


def test_primitives_and_result_containers_do_not_bind_to_namesakes(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path,
        "type ptr = u8\ntype tuple = u8\ntype felt = u8\ntype word = u8\ntype u256 = u8\n"
        "pub proc route(n: ptr<word>, u: u256) -> (felt, word) push.1 end\n",
    )
    assert not _uses(graph)
    engine = QueryEngine.from_graph(graph)
    assert [r["name"] for r in engine.type_references("pair:route")] == [
        "ptr",
        "word",
        "u256",
        "tuple",
        "felt",
        "word",
    ]


@pytest.mark.parametrize(
    "syntax",
    [
        "proc route(n: other::packet) push.1 end",
        "proc route(n: ptr<other::packet>) push.1 end",
        "proc route() -> other::packet push.1 end",
        "type Alias = other::packet",
        "type Wrapper = struct { n: other::packet }",
    ],
)
def test_unsupported_qualified_types_never_bind_a_prefix(tmp_path: Path, syntax: str) -> None:
    path = tmp_path / "pair.masm"
    path.write_text(f"type other = felt\ntype packet = felt\n{syntax}\n")
    graph = parse_file(str(path))
    assert graph.parse_diagnostics
    assert not _uses(graph)


def test_a_type_error_cannot_erase_an_adjacent_valid_declaration(tmp_path: Path) -> None:
    path = tmp_path / "pair.masm"
    path.write_text(
        "type other = felt\n"
        "type Packet = struct { n: felt }\n"
        "type Unsupported = [Packet; 2]\n"
        "type Alias = other # path continues\n::packet\n"
        "proc route(n: Packet) -> other::packet push.1 end\n"
    )
    graph = parse_file(str(path))
    assert graph.parse_diagnostics
    assert _uses(graph) == [("pair:route", "pair:Packet")]
    assert graph.nodes["pair:route"].parameters == (Parameter("n", TypeRef("Packet")),)
    assert graph.nodes["pair:route"].return_type is None


def test_declarations_survive_a_cycle_without_expanding_it(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path,
        "type Alpha = Bravo\ntype Bravo = Alpha\nproc route(n: Alpha) -> Alpha push.1 end\n",
    )
    assert _uses(graph) == [
        ("pair:Alpha", "pair:Bravo"),
        ("pair:Bravo", "pair:Alpha"),
        ("pair:route", "pair:Alpha"),
    ]


def test_declared_inputs_do_not_materialize_stack_operands(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path,
        "type Arg = felt\n"
        "pub proc inspect(n: ptr<Arg>, r: Arg) -> Arg push.1 end\n"
        "proc caller exec.inspect call.inspect procref.inspect end\n",
    )
    assert _uses(graph) == [("pair:inspect", "pair:Arg")]
    assert len(graph.nodes["pair:inspect"].parameters) == 2
    assert [
        (edge.source_id, edge.target_id, dict(edge.attributes)["opcode"])
        for edge in graph.edges
        if edge.kind == EdgeKind.CALLS
    ] == [
        ("pair:caller", "pair:inspect", "exec"),
        ("pair:caller", "pair:inspect", "call"),
    ]
    assert [site.syntax for site in graph.call_sites.values()] == ["exec.inspect", "call.inspect"]
    for site in graph.call_sites.values():
        assert site.arguments == ()
        assert "parameter_mapping_unverified" in site.gaps
    assert not graph.parameter_bindings


@pytest.mark.parametrize("depth", [256, 257])
def test_pointer_nesting_stops_at_the_miden_limit(tmp_path: Path, depth: int) -> None:
    value = "ptr<" * depth + "Arg" + ">" * depth
    graph = _parse(tmp_path, f"type Arg = felt\nproc inspect(n: {value}) drop end\n")
    [param] = graph.nodes["pair:inspect"].parameters
    ref = param.type_ref
    if depth > 256:
        assert ref is None
        assert not _uses(graph)
        return
    for _ in range(depth):
        assert ref is not None and ref.name == "ptr"
        [ref] = ref.generic_args
    assert ref == TypeRef("Arg")
    assert _uses(graph) == [("pair:inspect", "pair:Arg")]
