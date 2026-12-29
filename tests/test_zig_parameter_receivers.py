"""Read-only Zig parameter receivers require one local container and compatible method."""

from pathlib import Path

import pytest

from trailmark.models import CodeEdge, CodeGraph, EdgeConfidence, EdgeKind, NodeKind
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine
from trailmark.storage.graph_store import GraphStore

pytestmark = pytest.mark.mutation_fast

_SOURCE = """const Box = struct {
    fn get(_: Box) u32 { return 1; }
};
fn get() u32 { return 2; }
fn via(b: Box) u32 { return b.get(); }
fn direct() u32 { return get(); }
"""


def _calls(graph: CodeGraph, caller: str) -> list[CodeEdge]:
    return [e for e in graph.edges if e.kind == EdgeKind.CALLS and e.source_id == caller]


def _blocked(graph: CodeGraph, edge: CodeEdge) -> None:
    assert graph.nodes[edge.target_id].kind == NodeKind.PROXY
    assert edge.confidence == EdgeConfidence.UNCERTAIN
    assert dict(edge.attributes)["binding_blocked"] is True


def test_parameter_send_and_free_call_have_distinct_owners_sites_and_paths(tmp_path: Path) -> None:
    path = tmp_path / "case.zig"
    path.write_text(_SOURCE)
    graph = parse_file(str(path), "zig", strict=True)
    assert not graph.parse_diagnostics
    (via,) = _calls(graph, "case:via")
    (direct,) = _calls(graph, "case:direct")
    assert (via.target_id, via.confidence) == ("case:Box.get", EdgeConfidence.INFERRED)
    assert (direct.target_id, direct.confidence) == ("case:get", EdgeConfidence.CERTAIN)
    assert via.location and (via.location.start_line, via.location.start_col) == (5, 33)
    assert direct.location and (direct.location.start_line, direct.location.start_col) == (6, 28)
    assert dict(via.attributes) == {"binding_blocked": False, "syntax_recovery": False}
    assert graph.nodes["case:Box.get"].parameters[0].name == "_"
    assert {
        (e.source_id, e.target_id, e.confidence)
        for e in graph.edges
        if e.kind == EdgeKind.TYPE_USES
    } == {
        ("case:via", "case:Box", EdgeConfidence.CERTAIN),
        ("case:Box.get", "case:Box", EdgeConfidence.CERTAIN),
    }
    store = GraphStore(graph)
    engine = QueryEngine(store)
    assert engine.paths_between("case:via", "case:Box.get")
    assert not engine.paths_between("case:via", "case:get")
    assert engine.paths_between("case:direct", "case:get")
    assert not engine.paths_between("case:direct", "case:Box.get")
    (site,) = engine.call_sites("case:via")
    assert store.call_site_edges(site["id"]) == [via]
    assert site["receiver"]["expression"] == "b"
    assert site["syntax"] == "b.get()" and not site["arguments"]
    assert site["bindings"] == [{"target_id": "case:Box.get", "confidence": "inferred"}]
    restored = QueryEngine.from_snapshot(engine.to_snapshot())
    assert restored.call_sites("case:via") == [site]

    # The same parameter is immutable. Taking a mutable pointer would discard const.
    path.write_text(_SOURCE.replace("_: Box", "_: *Box"))
    changed = parse_file(str(path), "zig", strict=True)
    (unbound,) = _calls(changed, "case:via")
    _blocked(changed, unbound)
    assert _calls(changed, "case:direct") == [direct]
    assert unbound.location == via.location
    after = QueryEngine.from_graph(changed)
    assert not after.paths_between("case:via", "case:Box.get")
    diff = after.diff_against(restored)["call_sites"]
    assert [row["syntax"] for row in diff["removed"]] == ["b.get()"]
    assert [row["syntax"] for row in diff["added"]] == ["b.get()"]


@pytest.mark.parametrize("annotation", ["Box", "*const Box"])
@pytest.mark.parametrize(
    "expected", ["Box", "*const Box", "Self", "* const Self", "@This()", "*const @This()"]
)
def test_read_only_parameter_shapes_and_discarded_method_receiver(
    tmp_path: Path, annotation: str, expected: str
) -> None:
    path = tmp_path / "shapes.zig"
    path.write_text(
        f"fn via(n: u32, b: {annotation}) u32 {{ return b.get(n); }}\n"
        "const Box = struct {\n"
        "    const Self = @This();\n"
        f"    fn get(_: {expected}, value: u32) u32 {{ return value; }}\n"
        "};\n"
    )
    graph = parse_file(str(path), "zig", strict=True)
    (call,) = _calls(graph, "shapes:via")
    assert (call.target_id, call.confidence) == ("shapes:Box.get", EdgeConfidence.INFERRED)
    (site,) = QueryEngine.from_graph(graph).call_sites("shapes:via")
    assert [a["expression"] for a in site["arguments"]] == ["n"]


@pytest.mark.parametrize("reverse", [False, True])
def test_nested_container_identity_survives_reordering_and_quoted_dots(
    tmp_path: Path, reverse: bool
) -> None:
    path = tmp_path / "names.zig"
    first = """const Outer = struct {
    const Box = struct {
        fn @"get.key"(_: Outer.Box) u32 { return 1; }
    };
    fn via(b: Box) u32 { return b.@"get.key"(); }
};
"""
    second = """const @"Outer.Box" = struct {
    fn @"get.key"(_: @"Outer.Box") u32 { return 2; }
};
"""
    path.write_text(
        (second + first if reverse else first + second)
        + 'fn via(b: Outer.Box) u32 { return b.@"get.key"(); }\n'
        + 'fn literal(b: @"Outer.Box") u32 { return b.@"get.key"(); }\n'
    )
    graph = parse_file(str(path), "zig", strict=True)
    for name in ("names:Outer.via", "names:via"):
        (edge,) = _calls(graph, name)
        assert edge.target_id == r"names:Outer.Box.get\.key"
    (literal,) = _calls(graph, "names:literal")
    assert literal.target_id == r"names:Outer\.Box.get\.key"


@pytest.mark.parametrize("container", ["enum { one,", "union(enum) { one: u8,"])
def test_other_named_containers_retain_their_receiver_identity(
    tmp_path: Path, container: str
) -> None:
    path = tmp_path / "tag.zig"
    path.write_text(_SOURCE.replace("struct {", container))
    graph = parse_file(str(path), "zig", strict=True)
    (via,) = _calls(graph, "tag:via")
    assert via.target_id == "tag:Box.get"


@pytest.mark.parametrize(
    "annotation,method",
    [
        ("Box", "fn get() u32 { return 0; }"),
        ("Box", "fn get(_: Other) u32 { return 0; }"),
        ("Box", "fn get(_: *const Other) u32 { return 0; }"),
        ("Box", "fn get(_: Box, _: u32) u32 { return 0; }"),
        ("Box", "fn get(_: *Box) u32 { return 0; }"),
        ("*const Box", "fn get(_: *Box) u32 { return 0; }"),
        ("*Box", "fn get(_: *Box) u32 { return 0; }"),
        ("*Box", "fn get(_: *const Box) u32 { return 0; }"),
        ("?Box", "fn get(_: Box) u32 { return 0; }"),
        ("[]const Box", "fn get(_: Box) u32 { return 0; }"),
        ("*volatile Box", "fn get(_: Box) u32 { return 0; }"),
        ("anytype", "fn get(_: Box) u32 { return 0; }"),
        ("Box", "fn get(_: anytype) u32 { return 0; }"),
        ("Box", "fn get(comptime _: Box) u32 { return 0; }"),
        ("Box", "fn get(_: Box) u32 { return 0; } fn get(_: Box) u32 { return 1; }"),
        ("Box", "get: *const fn() u32, fn get(_: Box) u32 { return 0; }"),
    ],
)
def test_incompatible_or_ambiguous_member_cannot_bind_to_free_function(
    tmp_path: Path, annotation: str, method: str
) -> None:
    path = tmp_path / "reject.zig"
    path.write_text(
        "const Other = struct {};\n"
        f"const Box = struct {{ {method} }};\n"
        "fn get() u32 { return 9; }\n"
        f"fn via(b: {annotation}) u32 {{ return b.get(); }}\n"
    )
    graph = parse_file(str(path), "zig", strict=True)
    (call,) = _calls(graph, "reject:via")
    _blocked(graph, call)


@pytest.mark.parametrize(
    "parameters,body",
    [
        ("b: Box, maybe: ?Box", "if (maybe) |b| { _ = b.get(); }"),
        ("b: Box, items: []Box", "for (items) |b| { _ = b.get(); }"),
        ("b: Box", "{ const b = other; _ = b.get(); }"),
        ("b: Box", "const first, var b = pair;"),
        ("b: Box", "const first, var // shadow\n b = pair;"),
        ("b: Box", "const Box = Other;"),
        ("b: Box, comptime Box: type", ""),
        ("b: Box, b: Box", ""),
        ("comptime b: Box", ""),
    ],
)
def test_capture_or_shadow_blocks_parameter_inference_across_the_body(
    tmp_path: Path, parameters: str, body: str
) -> None:
    path = tmp_path / "shadow.zig"
    path.write_text(_SOURCE.replace("b: Box) u32 { return", f"{parameters}) u32 {{ {body} return"))
    graph = parse_file(str(path), "zig", strict=True)
    calls = _calls(graph, "shadow:via")
    assert len(calls) == 1 + body.count("b.get()")
    for call in calls:
        _blocked(graph, call)


def test_nested_type_conflicts_require_explicit_qualification(tmp_path: Path) -> None:
    path = tmp_path / "nested.zig"
    path.write_text(
        "const Box = struct { fn get(_: Box) u32 { return 2; } };\n"
        "const Outer = struct {\n"
        "    const Box = struct { fn get(_: Outer.Box) u32 { return 1; } };\n"
        "    fn via(b: Box) u32 { return b.get(); }\n"
        "    fn qualified(b: Outer.Box) u32 { return b.get(); }\n"
        "};\n"
    )
    graph = parse_file(str(path), "zig", strict=True)
    (unbound,) = _calls(graph, "nested:Outer.via")
    _blocked(graph, unbound)
    (qualified,) = _calls(graph, "nested:Outer.qualified")
    assert qualified.target_id == "nested:Outer.Box.get"


def test_recovery_blocks_typed_parameter_without_masking_other_calls(tmp_path: Path) -> None:
    path = tmp_path / "broken.zig"
    path.write_text(_SOURCE.replace("return b.get()", "const x = ; return b.get()"))
    graph = parse_file(str(path), "zig")
    assert graph.parse_diagnostics
    (via,) = _calls(graph, "broken:via")
    _blocked(graph, via)
    assert dict(via.attributes)["syntax_recovery"] is True
    (direct,) = _calls(graph, "broken:direct")
    assert (direct.target_id, direct.confidence) == ("broken:get", EdgeConfidence.CERTAIN)


@pytest.mark.parametrize(
    "declaration",
    [
        'const Box = @import("box.zig").Box;',
        'const Box = @import("box.zig");',
        "const Box = struct {};",
        "const Box = struct { fn get(_: Box) u32 {return 3;} }; const Box = struct {};",
        'const Box = struct { fn get(_: Box) u32 {return 3;} }; const Box = @import("box.zig");',
    ],
)
def test_imported_unknown_or_duplicate_receiver_never_uses_a_directory_namesake(
    tmp_path: Path, declaration: str
) -> None:
    (tmp_path / "box.zig").write_text(_SOURCE)
    (tmp_path / "use.zig").write_text(declaration + "\nfn via(b: Box) u32 { return b.get(); }\n")
    graph = parse_directory(str(tmp_path), "zig", strict=True)
    (unknown,) = _calls(graph, "use:via")
    _blocked(graph, unknown)
    (known,) = _calls(graph, "box:via")
    assert known.target_id == "box:Box.get"
