"""Generic parameters belong to their declaring source item."""

from pathlib import Path

import pytest

from trailmark.parse import parse_file
from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast


@pytest.mark.parametrize(
    ("suffix", "body", "identities"),
    [
        ("cpp", 'const char *sample(){ return "ordinary"; }', ("sample",)),
        (
            "cs",
            'class Tool { static string Sample(){ return "ordinary"; } }',
            ("Tool", "Tool.Sample"),
        ),
        ("dart", 'class Tool { String sample() => "ordinary"; }', ("Tool", "Tool.sample")),
        ("go", 'package pair\nfunc Sample() string { return "ordinary" }', ("Sample",)),
        (
            "java",
            'class Tool { static String sample(){ return "ordinary"; } }',
            ("Tool", "Tool.sample"),
        ),
        ("kt", 'class Tool {\n fun sample(): String = "ordinary"\n}', ("Tool", "Tool.sample")),
        ("swift", 'func sample() -> String { return "ordinary" }', ("sample",)),
        ("ts", 'function sample() { return "ordinary"; }', ("sample",)),
    ],
)
def test_literal_edit_cannot_change_generic_declarations(
    tmp_path: Path, suffix: str, body: str, identities: tuple[str, ...]
) -> None:
    path = tmp_path / f"pair.{suffix}"
    before = None
    for text in ("ordinary", "template<Ghost>"):
        path.write_text(body.replace("ordinary", text) + "\n")
        graph = parse_file(str(path), strict=True)
        for name in identities:
            unit = graph.nodes["pair:" + name]
            assert unit.type_parameters == ()
        engine = QueryEngine.from_graph(graph)
        if before is not None:
            assert not engine.diff_against(before)["nodes"]["modified"]
        before = engine


@pytest.mark.parametrize(
    ("suffix", "src", "owners"),
    [
        (
            "cpp",
            "template<class U> struct Box {};\ntemplate<class T = Box<int>> T id(T n){return n;}",
            {"Box": "U", "id": "T"},
        ),
        ("cs", "class Box<U> { public T Id<T>(T n){ return n; } }", {"Box": "U", "Box.Id": "T"}),
        ("dart", "class Box<U> { T id<T>(T n) => n; }", {"Box": "U", "Box.id": "T"}),
        (
            "go",
            "package pair\ntype Box[U any] struct{}\nfunc Id[T any](n T) T { return n }",
            {"Box": "U", "Id": "T"},
        ),
        ("java", "class Box<U> { public <T> T id(T n){ return n; } }", {"Box": "U", "Box.id": "T"}),
        ("kt", "class Box<U> {\n fun <T> id(n:T):T = n\n}", {"Box": "U", "Box.id": "T"}),
        (
            "swift",
            "class Box<U> { func id<T>(_ n:T) -> T { return n } }",
            {"Box": "U", "Box.id": "T"},
        ),
        (
            "ts",
            "class Box<U> { id<T>(n:T): T { return n; } }\nconst identity = <F>(n:F) => n;",
            {"Box": "U", "Box.id": "T", "identity": "F"},
        ),
    ],
)
def test_parameter_is_attached_to_its_declaring_owner(
    tmp_path: Path, suffix: str, src: str, owners: dict[str, str]
) -> None:
    path = tmp_path / f"pair.{suffix}"
    path.write_text(src + "\n")
    graph = parse_file(str(path), strict=True)
    assert {
        k: [param.name for param in v.type_parameters]
        for k, v in graph.nodes.items()
        if v.type_parameters
    } == {"pair:" + key: [value] for key, value in owners.items()}
    if suffix == "cpp":
        default = graph.nodes["pair:id"].type_parameters[0].default
        assert default is not None and default.name == "Box<int>"


def test_nested_generic_calls_and_comments_cannot_claim_the_parameter_list(tmp_path: Path) -> None:
    path = tmp_path / "pair.ts"
    path.write_text(
        "class Box<T> {\n"
        '  label = "template<Other>";\n'
        "  select<V>(v: V): V { return v; }\n"
        "  read() { return this.select<number>(42); }\n"
        "}\n"
        "function plain(n: Box<number>): number { return n.read(); }\n"
    )
    graph = parse_file(str(path), strict=True)
    assert [p.name for p in graph.nodes["pair:Box"].type_parameters] == ["T"]
    assert [p.name for p in graph.nodes["pair:Box.select"].type_parameters] == ["V"]
    assert not graph.nodes["pair:Box.read"].type_parameters
    assert not graph.nodes["pair:plain"].type_parameters
