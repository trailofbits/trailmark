"""Objective-C free calls obey C declarators, lexical scope and source linkage."""

from pathlib import Path

import pytest

from trailmark.models import CodeEdge, CodeGraph, EdgeConfidence, EdgeKind, NodeKind
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _calls(graph: CodeGraph, owner: str) -> list[CodeEdge]:
    return [e for e in graph.edges if e.source_id == owner and e.kind == EdgeKind.CALLS]


def _blocked(graph: CodeGraph, call: CodeEdge) -> None:
    assert graph.nodes[call.target_id].kind == NodeKind.PROXY
    assert call.confidence == EdgeConfidence.UNCERTAIN
    assert dict(call.attributes)["binding_blocked"] is True
    assert dict(call.attributes)["binding_reason"] == "lexical_callable"


@pytest.mark.parametrize("extension", ["m", "mm"])
def test_move_and_hide_function_without_changing_the_other_caller(
    tmp_path: Path, extension: str
) -> None:
    provider = tmp_path / f"lib.{extension}"
    source = tmp_path / f"pair.{extension}"
    body = "int alpha(int n) { return n; }\n"
    calls = (
        "int route(int (*beta)(int alpha)) { return alpha(7); }\n"
        "int direct(void) { return alpha(8); }\n"
    )
    source.write_text(body + calls)
    module = rf"pair\.{extension}"
    target = rf"lib\.{extension}:alpha"
    route, direct = f"{module}:route", f"{module}:direct"
    local = parse_directory(str(tmp_path), "objc", strict=True)
    for owner in (route, direct):
        (edge,) = _calls(local, owner)
        assert (edge.target_id, edge.confidence) == (f"{module}:alpha", EdgeConfidence.CERTAIN)

    provider.write_text(body)
    source.write_text("int alpha(int);\n" + calls)
    moved = parse_directory(str(tmp_path), "objc", strict=True)
    for owner in (route, direct):
        (edge,) = _calls(moved, owner)
        assert (edge.target_id, edge.confidence) == (target, EdgeConfidence.INFERRED)
    assert [p.name for p in moved.nodes[route].parameters] == ["beta"]

    source.write_text(source.read_text().replace("(*beta)", "(*alpha)"))
    hidden = parse_directory(str(tmp_path), "objc", strict=True)
    assert not hidden.parse_diagnostics
    assert [p.name for p in hidden.nodes[route].parameters] == ["alpha"]
    (callback,) = _calls(hidden, route)
    _blocked(hidden, callback)
    (control,) = _calls(hidden, direct)
    assert (control.target_id, control.confidence) == (target, EdgeConfidence.INFERRED)
    engine = QueryEngine.from_graph(hidden)
    assert not engine.paths_between(route, target)
    assert engine.paths_between(direct, target) == [[direct, target]]
    (site,) = engine.call_sites(route)
    assert (site["syntax"], site["location"]["start_line"]) == ("alpha(7)", 2)
    assert site["bindings"] == [{"target_id": callback.target_id, "confidence": "uncertain"}]
    restored = QueryEngine.from_snapshot(engine.to_snapshot())
    assert restored.call_sites(route) == [site]
    changes = restored.diff_against(QueryEngine.from_graph(moved))
    assert changes["edges"]["removed"] == [
        {"source": route, "target": target, "kind": "calls", "confidence": "inferred"}
    ]


@pytest.mark.parametrize("extension", ["m", "mm"])
@pytest.mark.parametrize(
    "parameter",
    ["int (*alpha)(int)", "int alpha(int)", "int (^alpha)(int)", "int (*const alpha)(int)"],
)
def test_same_file_parameter_keeps_indirect_site(
    tmp_path: Path, extension: str, parameter: str
) -> None:
    path = tmp_path / f"pair.{extension}"
    path.write_text(
        "int alpha(int n) { return n; }\n"
        f"int route({parameter}) {{ return (alpha)(7); }}\n"
        "int (*factory(int (*alpha)(int)))(int) { alpha(8); return alpha; }\n"
        "int direct(void) { return alpha(9); }\n"
    )
    graph = parse_file(str(path), "objc", strict=True)
    for owner in ("pair:route", "pair:factory"):
        (param,) = graph.nodes[owner].parameters
        assert param.name == "alpha"
        assert param.type_ref and param.type_ref.name == "int"
        (call,) = _calls(graph, owner)
        _blocked(graph, call)
    (control,) = _calls(graph, "pair:direct")
    assert (control.target_id, control.confidence) == ("pair:alpha", EdgeConfidence.CERTAIN)


def test_pointer_variables_end_at_their_lexical_scope(tmp_path: Path) -> None:
    path = tmp_path / "pair.m"
    path.write_text(
        "int alpha(int n) { return n; }\n"
        "int beta(int n) { return n+1; }\n"
        "int route(void) {\n"
        "    alpha(0);\n"
        "    { int (*alpha)(int) = &beta; alpha(1); (*alpha)(2); }\n"
        "    alpha(3);\n"
        "    for (int (*alpha)(int) = beta; alpha(4); ) { alpha(5); break; }\n"
        "    return alpha(6);\n"
        "}\n"
    )
    graph = parse_file(str(path), "objc", strict=True)
    calls = _calls(graph, "pair:route")
    assert [e.location.start_line for e in calls if e.location] == [4, 5, 5, 6, 7, 7, 8]
    for index in (0, 3, 6):
        assert (calls[index].target_id, calls[index].confidence) == (
            "pair:alpha",
            EdgeConfidence.CERTAIN,
        )
    for index in (1, 4, 5):
        _blocked(graph, calls[index])
    assert dict(calls[2].attributes)["indirect_call"] is True
    assert calls[2].confidence == EdgeConfidence.UNCERTAIN
    assert graph.nodes[calls[2].target_id].kind == NodeKind.PROXY
    assert not QueryEngine.from_graph(graph).paths_between("pair:route", "pair:beta")


def test_file_pointer_and_local_prototype_are_distinct(tmp_path: Path) -> None:
    (tmp_path / "lib.m").write_text("int alpha(int n) { return n; }\n")
    (tmp_path / "pair.m").write_text(
        "int beta(int n) { return n+1; }\n"
        "static int (*alpha)(int) = &beta;\n"
        "int route(void) { return alpha(7); }\n"
    )
    (tmp_path / "other.m").write_text(
        "int direct(void) { extern int alpha(int); return alpha(8); }\n"
    )
    graph = parse_directory(str(tmp_path), "objc", strict=True)
    (callback,) = _calls(graph, r"pair\.m:route")
    _blocked(graph, callback)
    (direct,) = _calls(graph, r"other\.m:direct")
    assert (direct.target_id, direct.confidence) == (r"lib\.m:alpha", EdgeConfidence.INFERRED)


def test_block_owns_callback_invocation_and_inherits_visible_values(tmp_path: Path) -> None:
    path = tmp_path / "pair.m"
    path.write_text(
        "int alpha(int n) { return n; }\n"
        "int beta(int n) { return n+1; }\n"
        "void route(int (*alpha)(int)) {\n"
        "    int (^f)(void) = ^{ return alpha(7); };\n"
        "    int (^g)(int (*)(int)) = ^(int (*beta)(int)){ return beta(8); };\n"
        "    int (^h)(int (*)(int)) = ^int(int (*beta)(int)){ return beta(9); };\n"
        "    beta(10);\n"
        "}\n"
    )
    graph = parse_file(str(path), "objc", strict=True)
    blocks = [n for n in graph.nodes.values() if n.id.startswith("pair:route.$block@")]
    assert [[p.name for p in n.parameters] for n in blocks] == [[], ["beta"], ["beta"]]
    for block in blocks:
        (call,) = _calls(graph, block.id)
        _blocked(graph, call)
        assert call.location and call.location.start_line == block.location.start_line
    (control,) = [c for c in _calls(graph, "pair:route") if not dict(c.attributes).get("deferred")]
    assert (control.target_id, control.confidence) == ("pair:beta", EdgeConfidence.CERTAIN)


@pytest.mark.parametrize("extension", ["m", "mm"])
@pytest.mark.parametrize(
    "prefix",
    [
        "static int alpha(int n)",
        "static int alpha(int);\nint alpha(int n)",
        "static int alpha(int);\nextern int alpha(int);\nint alpha(int n)",
        "#define DEF(x) static int x(int n)\nDEF(alpha)",
        "static int alpha(int);\n#define DEF(x) int x(int n)\nDEF(alpha)",
        "static int alpha(int);\n#define DEF(x) static int x(int n)\nDEF(alpha)",
        "#define LOCAL_FN static int alpha(int n)\nLOCAL_FN",
    ],
)
def test_static_function_cannot_satisfy_another_translation_unit(
    tmp_path: Path, extension: str, prefix: str
) -> None:
    provider = tmp_path / f"lib.{extension}"
    source = tmp_path / f"pair.{extension}"
    source.write_text("int alpha(int);\nint route(void) { return alpha(7); }\n")
    body = " { return n; }\nint local(void) { return alpha(8); }\n"
    target = rf"lib\.{extension}:alpha"
    route, local = rf"pair\.{extension}:route", rf"lib\.{extension}:local"
    provider.write_text("int alpha(int n)" + body)
    external = parse_directory(str(tmp_path), "objc", strict=True)
    assert not dict(external.nodes[target].attributes).get("internal_linkage")
    (public,) = _calls(external, route)
    assert (public.target_id, public.confidence) == (target, EdgeConfidence.INFERRED)

    provider.write_text(prefix + body)
    private = parse_directory(str(tmp_path), "objc")
    linkage = [v for k, v in private.nodes[target].attributes if k == "internal_linkage"]
    assert len(linkage) == 1 and linkage[0] is True
    if prefix.startswith("#define LOCAL_FN"):
        assert dict(private.nodes[target].attributes)["signature_macro"] == "LOCAL_FN"
    else:
        assert not private.parse_diagnostics
    (internal,) = _calls(private, local)
    assert (internal.target_id, internal.confidence) == (target, EdgeConfidence.CERTAIN)
    (unresolved,) = _calls(private, route)
    assert private.nodes[unresolved.target_id].kind == NodeKind.PROXY
    engine = QueryEngine.from_graph(private)
    assert not engine.paths_between(route, target)
    assert engine.paths_between(local, target) == [[local, target]]
    assert [site["syntax"] for site in engine.call_sites(route)] == ["alpha(7)"]
    assert [item["id"] for item in engine.callers_of(target)] == [local]


def test_explicit_static_prototype_does_not_capture_a_local_parameter(tmp_path: Path) -> None:
    path = tmp_path / "pair.m"
    path.write_text(
        "static int alpha(int);\n"
        "int route(int (*alpha)(int)) { return alpha(7); }\n"
        "int direct(void) { return alpha(8); }\n"
        "static int alpha(int n) { return n; }\n"
    )
    graph = parse_file(str(path), "objc", strict=True)
    (callback,) = _calls(graph, "pair:route")
    _blocked(graph, callback)
    (control,) = _calls(graph, "pair:direct")
    assert (control.target_id, control.confidence) == ("pair:alpha", EdgeConfidence.CERTAIN)


@pytest.mark.parametrize("directive", ["include", "import"])
def test_static_header_uses_only_the_visible_namesake(tmp_path: Path, directive: str) -> None:
    (tmp_path / "Real.h").write_text("static inline int alpha(int n) { return n; }\n")
    (tmp_path / "Other.h").write_text("static inline int alpha(int n) { return n+1; }\n")
    path = tmp_path / "pair.m"
    caller = "int route(void) { return alpha(7); }\n"
    for header in ("Real", "Other"):
        path.write_text(f'#{directive} "{header}.h"\n' + caller)
        graph = parse_directory(str(tmp_path), "objc", strict=True)
        (edge,) = _calls(graph, r"pair\.m:route")
        assert (edge.target_id, edge.confidence) == (rf"{header}\.h:alpha", EdgeConfidence.INFERRED)
        assert "include_unverified" not in dict(edge.attributes)

    path.write_text("int alpha(int);\n" + caller)
    graph = parse_directory(str(tmp_path), "objc", strict=True)
    (edge,) = _calls(graph, r"pair\.m:route")
    assert graph.nodes[edge.target_id].kind == NodeKind.PROXY
    assert dict(edge.attributes)["external_prototype"] is True


def test_returned_pointer_call_keeps_the_factory_and_an_indirect_site(tmp_path: Path) -> None:
    (tmp_path / "lib.m").write_text(
        "int alpha(int n) { return n; }\nint (*factory(void))(int) { return &alpha; }\n"
    )
    (tmp_path / "pair.m").write_text(
        "int (*factory(void))(int);\n"
        "int (alpha)(int);\n"
        "int route(void) { return factory()(7); }\n"
        "int direct(void) { return alpha(8); }\n"
    )
    graph = parse_directory(str(tmp_path), "objc", strict=True)
    returned, factory = _calls(graph, r"pair\.m:route")
    assert returned.confidence == EdgeConfidence.UNCERTAIN
    assert dict(returned.attributes)["indirect_call"] is True
    assert graph.nodes[returned.target_id].kind == NodeKind.PROXY
    assert (factory.target_id, factory.confidence) == (r"lib\.m:factory", EdgeConfidence.INFERRED)
    (direct,) = _calls(graph, r"pair\.m:direct")
    assert (direct.target_id, direct.confidence) == (r"lib\.m:alpha", EdgeConfidence.INFERRED)


def test_block_prototype_hides_parameter_only_within_its_scope(tmp_path: Path) -> None:
    path = tmp_path / "pair.m"
    path.write_text(
        "int alpha(int n) { return n; }\n"
        "int route(int (*alpha)(int)) {\n"
        "    alpha(7);\n"
        "    { extern int alpha(int); alpha(8); }\n"
        "    return alpha(9);\n"
        "}\n"
    )
    graph = parse_file(str(path), "objc", strict=True)
    before, direct, after = _calls(graph, "pair:route")
    _blocked(graph, before)
    assert (direct.target_id, direct.confidence) == ("pair:alpha", EdgeConfidence.CERTAIN)
    _blocked(graph, after)


def test_method_and_nested_blocks_keep_the_parameter_in_scope(tmp_path: Path) -> None:
    path = tmp_path / "pair.mm"
    path.write_text(
        "int alpha(int n) { return n; }\n"
        "__attribute__((objc_root_class))\n"
        "@interface Box @end\n"
        "@implementation Box\n"
        "- (void)run:(int (*)(int))alpha {\n"
        "    void (^outer)(void) = ^{\n"
        "        int (^inner)(void) = ^{ return alpha(7); };\n"
        "    };\n"
        "}\n"
        "- (int)direct { return alpha(8); }\n"
        "@end\n"
    )
    graph = parse_file(str(path), "objc", strict=True)
    (inner,) = [
        n.id
        for n in graph.nodes.values()
        if n.kind == NodeKind.FUNCTION and n.id.count(".$block@") == 2
    ]
    (call,) = _calls(graph, inner)
    _blocked(graph, call)
    assert call.location and call.location.start_line == 7
    (direct,) = _calls(graph, "pair:Box.direct")
    assert direct.target_id == "pair:alpha"
