"""Wrapped types must resolve in their own signature and source language."""

from pathlib import Path

import pytest

from trailmark.analysis.proxies import materialize_type_use_edges
from trailmark.models import CodeGraph, EdgeConfidence, EdgeKind
from trailmark.parse import parse_directory, parse_file
from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast

# Each program uses one type in the input and another in the result. The
# neighboring function keeps its original signature when the input changes.
_CASES = [
    (
        "c",
        "c",
        "struct Alpha { int n; }; struct Bravo { int n; }; enum Out { Ready };\n",
        "enum Out route(struct Alpha *p) { return Ready; }\n",
        "struct Alpha",
    ),
    (
        "go",
        "go",
        "package pair\ntype Alpha int\ntype Bravo int\ntype Out int\n",
        "func route(p []*Alpha) (*Out, error) { return nil, nil }\n",
        "[]*Alpha",
    ),
    (
        "zig",
        "zig",
        "const Alpha = struct { n: u8 }; const Bravo = struct { n: u8 };\n"
        "const Out = struct { n: u8 };\n",
        "pub fn route(_: []const *const Alpha) ?*Out { return null; }\n",
        "[]const *const Alpha",
    ),
    (
        "rust",
        "rs",
        "struct Alpha; struct Bravo; struct Out;\n",
        "fn route(_: Option<Box<Alpha>>) -> Result<&'static Out, ()> { Err(()) }\n",
        "Option<Box<Alpha>>",
    ),
    (
        "erlang",
        "erl",
        "-module(pair).\n-record(alpha, {n}).\n-record(bravo, {n}).\n-record(out, {n}).\n",
        "-spec route(#alpha{}) -> #out{}.\nroute(_) -> #out{}.\n",
        "#alpha{}",
    ),
]


def _uses(graph: CodeGraph) -> list[tuple[str, str]]:
    materialize_type_use_edges(graph)
    materialize_type_use_edges(graph)
    result = []
    for edge in graph.edges:
        if edge.kind == EdgeKind.TYPE_USES:
            assert edge.confidence == EdgeConfidence.CERTAIN
            assert dict(edge.attributes)["type_name"] == graph.nodes[edge.target_id].name
            result.append((edge.source_id, edge.target_id))
    return sorted(result)


@pytest.mark.parametrize(("language", "ext", "types", "function", "spelling"), _CASES)
def test_signature_retarget(
    tmp_path: Path, language: str, ext: str, types: str, function: str, spelling: str
) -> None:
    path = tmp_path / f"pair.{ext}"
    alpha, bravo, out = ("alpha", "bravo", "out") if ext == "erl" else ("Alpha", "Bravo", "Out")
    (tmp_path / "foreign.py").write_text(f"class {alpha}: pass\nclass {out}: pass\n")
    suffix = "/1" if ext == "erl" else ""
    module = r"pair\.c" if ext == "c" else "pair"
    route = f"{module}:route{suffix}"
    steady = f"{module}:steady{suffix}"
    queries = []
    for name in (alpha, bravo):
        path.write_text(types + function.replace(alpha, name) + function.replace("route", "steady"))
        graph = parse_directory(str(tmp_path), language=f"{language},python")
        assert not graph.parse_diagnostics
        assert _uses(graph) == sorted(
            [
                (route, f"{module}:{name}"),
                (route, f"{module}:{out}"),
                (steady, f"{module}:{alpha}"),
                (steady, f"{module}:{out}"),
            ]
        )
        query = QueryEngine.from_graph(graph)
        assert query.type_references(route)[0]["name"] == spelling.replace(alpha, name)
        assert query.type_references(steady)[0]["name"] == spelling
        queries.append(query)
    diff = queries[1].diff_against(queries[0])
    for section, leaf in [("removed", alpha), ("added", bravo)]:
        assert [
            (e["source"], e["target"]) for e in diff["edges"][section] if e["kind"] == "type_uses"
        ] == [(route, f"{module}:{leaf}")]


@pytest.mark.parametrize(
    ("ext", "source", "target"),
    [
        ("go", "package pair\ntype T int\nfunc route[T any](x *T) *T { return x }", None),
        (
            "go",
            "package pair\ntype Alpha int\nfunc route() (Alpha, error) { return 1, nil }",
            "Alpha",
        ),
        ("go", "package pair\ntype Alpha int\nfunc route(n map[Alpha][]*Alpha) {}", "Alpha"),
        (
            "go",
            "package pair\ntype T int\ntype Bag[A any] struct {}\n"
            "func (b Bag[T]) route(x []*T) *T { return nil }",
            None,
        ),
        (
            "go",
            "package pair\ntype Alpha int\nfunc route(x ...*Alpha) { }",
            "Alpha",
        ),
        ("go", 'package pair\nimport "time"\ntype Time int\nfunc route(x *time.Time) {}', None),
        ("rs", "struct T; fn route<T>(x: Option<T>) -> Option<T> { x }", None),
        (
            "rs",
            "struct T; struct Bag<A>(A); impl<T> Bag<T> { fn route(_: Option<T>) {} }",
            None,
        ),
        ("rs", "struct Alpha; mod other { pub struct Alpha; } fn route(_: &other::Alpha) {}", None),
        (
            "rs",
            "struct Alpha; fn route(_: (&Alpha, [Alpha; 2])) -> *const Alpha { &Alpha }",
            "Alpha",
        ),
        ("rs", "struct Alpha; fn route() { let _: Option<Alpha> = None; }", None),
        ("zig", "const Alpha = struct { n: u8 }; pub fn route(_: [3]*Alpha) void {}", "Alpha"),
        (
            "zig",
            "const Alpha = struct { n: u8 };\n"
            "pub fn route(_: *const Alpha) !*Alpha { unreachable; }",
            "Alpha",
        ),
        (
            "zig",
            "const Alpha = struct { n: u8 }; pub fn route(_: [@sizeOf(Alpha)]u8) void {}",
            None,
        ),
        (
            "c",
            "typedef struct { int n; } Alpha; int route(struct Alpha *p) { return 0; }",
            None,
        ),
        ("c", "struct Alpha; int route(struct Alpha *p) { return 0; }", "Alpha"),
        ("c", "int route(struct Alpha *p) { return 0; } struct Alpha { int n; };", None),
        (
            "c",
            "struct Alpha; int route(struct Alpha *p) { return 0; } struct Alpha { int n; };",
            "Alpha",
        ),
        (
            "erl",
            "-module(pair).\n-type alpha() :: integer().\n"
            "-spec route(#alpha{}) -> ok.\nroute(_) -> ok.",
            None,
        ),
        (
            "erl",
            "-module(pair).\n-record(alpha,{n}).\n-spec route(integer()) -> #alpha{}.\n"
            "route(_) -> #alpha{}.\nroute(_, _) -> #alpha{}.",
            "alpha",
        ),
    ],
)
def test_signature_boundaries(tmp_path: Path, ext: str, source: str, target: str | None) -> None:
    path = tmp_path / f"pair.{ext}"
    path.write_text(source + "\n")
    graph = parse_file(str(path))
    assert not graph.parse_diagnostics
    suffix = "/1" if ext == "erl" else ""
    assert _uses(graph) == ([(f"pair:route{suffix}", f"pair:{target}")] if target else [])


@pytest.mark.parametrize(
    ("ext", "source", "owner", "target"),
    [
        (
            "rs",
            "struct Alpha; mod nested { pub struct Alpha; fn route(_: Option<Alpha>) {} }",
            "pair.nested:route",
            "pair.nested:Alpha",
        ),
        (
            "rs",
            "struct Alpha; mod nested { use elsewhere::Alpha; fn route(_: Option<Alpha>) {} }",
            "pair.nested:route",
            None,
        ),
        (
            "zig",
            "const Bag = struct { const Alpha = struct { n: u8 };\n"
            "pub fn route(_: *Alpha) void {} };",
            "pair:Bag.route",
            "pair:Bag.Alpha",
        ),
    ],
)
def test_nested_signature_lookup(
    tmp_path: Path, ext: str, source: str, owner: str, target: str | None
) -> None:
    path = tmp_path / f"pair.{ext}"
    path.write_text(source + "\n")
    graph = parse_file(str(path))
    assert not graph.parse_diagnostics
    assert owner in graph.nodes
    assert _uses(graph) == ([(owner, target)] if target else [])


@pytest.mark.parametrize(("language", "ext", "types", "function", "spelling"), _CASES)
def test_missing_local_wrapped_type(
    tmp_path: Path, language: str, ext: str, types: str, function: str, spelling: str
) -> None:
    lower = ext == "erl"
    alpha, out = ("alpha", "out") if lower else ("Alpha", "Out")
    (tmp_path / f"pair.{ext}").write_text(
        types.replace(alpha, "absent").replace(out, "gone") + function
    )
    (tmp_path / "foreign.py").write_text(f"class {alpha}: pass\nclass {out}: pass\n")
    graph = parse_directory(str(tmp_path), language=f"{language},python")
    assert not graph.parse_diagnostics
    assert _uses(graph) == []
