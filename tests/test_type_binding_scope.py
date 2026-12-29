"""Name-based type edges must respect declaration scopes before and after graph merging."""

from pathlib import Path

import pytest

from trailmark.analysis.proxies import materialize_type_use_edges
from trailmark.models import CodeGraph, EdgeKind
from trailmark.parse import parse_directory
from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _dependencies(graph: CodeGraph) -> list[tuple[str, str]]:
    return sorted((e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.TYPE_USES)


@pytest.mark.parametrize(
    ("suffix", "source", "identity", "ordinary"),
    [
        (
            "kt",
            "interface Bound\n"
            "class T\n"
            "class Owner<T> { fun get(n:T):T = n\n"
            "}\n"
            "fun <T: Bound> id(n:T):T = n\n"
            "fun other(n:T):T = n\n",
            "id",
            "other",
        ),
        (
            "java",
            "interface Bound {}\n"
            "class T {}\n"
            "class Owner<T> { T get(T n){return n;} }\n"
            "class Test { <T extends Bound> T id(T n){return n;} T other(T n){return n;} }\n",
            "Test.id",
            "Test.other",
        ),
        (
            "py",
            "class Bound: pass\n"
            "class T: pass\n"
            "class Owner[T]:\n"
            "    def get(self,n:T)->T: return n\n"
            "def identity[T: Bound](n:T)->T: return n\n"
            "def other(n:T)->T: return n\n",
            "identity",
            "other",
        ),
        (
            "ts",
            "interface Bound {}\n"
            "class T {}\n"
            "class Owner<T> { get(n:T):T {return n;} }\n"
            "function id<T extends Bound>(n: T): T { return n; }\n"
            "function other(n:T):T {return n;}\n",
            "id",
            "other",
        ),
    ],
)
def test_type_parameters_hide_only_their_own_type_names(
    tmp_path: Path, suffix: str, source: str, identity: str, ordinary: str
) -> None:
    path = tmp_path / ("pair." + suffix)
    path.write_text(source)
    original = parse_directory(str(tmp_path), "auto", strict=True)
    expected = sorted([("pair:" + identity, "pair:Bound"), ("pair:" + ordinary, "pair:T")])
    assert _dependencies(original) == expected
    engine = QueryEngine.from_graph(original)
    assert engine.type_references("pair:Owner.get")[0]["name"] == "T"
    assert engine.type_references("pair:" + identity)[0]["name"] == "T"
    # No local T is needed to demonstrate the accidental foreign fallback.
    path.write_text(
        source.replace("class T {}", "").replace("class T: pass", "").replace("class T\n", "")
    )
    (tmp_path / "outside.rb").write_text("class T\nend\n")
    merged = parse_directory(str(tmp_path), "auto", strict=True)
    materialize_type_use_edges(merged)
    assert _dependencies(merged) == sorted(
        [("pair:" + identity, "pair:Bound"), ("pair:" + ordinary, "outside:T")]
    )


def test_own_parameter_masks_a_named_type_without_hiding_its_constraint(tmp_path: Path) -> None:
    (tmp_path / "pair.go").write_text(
        "package pair\ntype T int\ntype Bound interface { Label() string }\n"
        "func Id[T Bound](n T) T {return n}\nfunc Other(n T) T {return n}\n"
    )
    graph = parse_directory(str(tmp_path), "go", strict=True)
    assert _dependencies(graph) == [("pair:Id", "pair:Bound"), ("pair:Other", "pair:T")]


def test_generic_parameter_does_not_change_an_unrelated_binding(tmp_path: Path) -> None:
    path = tmp_path / "pair.ts"
    views = []
    for param in ("", "<T>", ""):
        path.write_text(
            "export class T {}\n"
            f"export function route{param}(value:T): T {{ return value; }}\n"
            "export function steady(value:T): T { return value; }\n"
        )
        graph = parse_directory(str(tmp_path), "typescript", strict=True)
        assert _dependencies(graph) == ([("pair:route", "pair:T")] if not param else []) + [
            ("pair:steady", "pair:T")
        ]
        views.append(QueryEngine.from_graph(graph))
    for left, right, which in [(0, 1, "removed"), (1, 2, "added")]:
        delta = views[right].diff_against(views[left])
        rows = [r for r in delta["edges"][which] if r["kind"] == "type_uses"]
        assert [(e["source"], e["target"]) for e in rows] == [("pair:route", "pair:T")]


@pytest.mark.parametrize("ext", ["fc", "func"])
@pytest.mark.parametrize("languages", ["func,python", "python,func", "auto"])
def test_func_types_do_not_bind_to_foreign_names(tmp_path: Path, ext: str, languages: str) -> None:
    (tmp_path / ("pair." + ext)).write_text(
        "cell route(cell n) { return n; }\nint steady(int n) { return n; }\n"
        "() recv_internal() { }\n"
    )
    (tmp_path / "outside.py").write_text(
        "class cell: pass\nclass int: pass\ndef use(value:cell)->cell: return value\n"
    )
    graph = parse_directory(str(tmp_path), languages, strict=True)
    assert _dependencies(graph) == [("outside:use", "outside:cell")]
    engine = QueryEngine.from_graph(graph)
    assert [r["name"] for r in engine.type_references("pair:route")] == ["cell", "cell"]


def test_bounded_method_inside_a_generic_class_uses_both_scopes(tmp_path: Path) -> None:
    (tmp_path / "pair.ts").write_text(
        "class T {}\nclass U {}\nclass Bound {}\n"
        "class Container<T> { select<U extends Bound>(x:T, y:U):U {return y;} }\n"
        "function other(x:T, y:U):U { return y; }\n"
    )
    graph = parse_directory(str(tmp_path), "typescript", strict=True)
    assert _dependencies(graph) == [
        ("pair:Container.select", "pair:Bound"),
        ("pair:other", "pair:T"),
        ("pair:other", "pair:U"),
    ]
    engine = QueryEngine.from_graph(graph)
    saved = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    assert saved.diff_against(engine)["edges"] == {"added": [], "removed": []}


def test_out_of_line_receiver_does_not_introduce_the_types_original_names(tmp_path: Path) -> None:
    (tmp_path / "pair.go").write_text(
        "package pair\ntype T int\ntype Box[T any] struct{}\n"
        "func (b Box[V]) Apply(n T) T { return n }\n"
    )
    graph = parse_directory(str(tmp_path), "go", strict=True)
    assert _dependencies(graph) == [("pair:Box.Apply", "pair:T")]
