"""A C# base list describes types. Position alone cannot identify a base class."""

import json
from pathlib import Path

import pytest

from tests.parse_work import count_work
from trailmark.models.edges import EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeOrigin
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _parse(directory: Path, source: str, *, single: bool = False, **files: str) -> CodeGraph:
    main = directory / "Main.cs"
    main.write_text(source)
    for name, text in files.items():
        (directory / f"{name}.cs").write_text(text)
    graph = (
        parse_file(str(main), "c_sharp", strict=True)
        if single
        else parse_directory(str(directory), "c_sharp", strict=True)
    )
    assert not graph.parse_diagnostics
    return graph


def _bases(graph: CodeGraph) -> list[tuple[str, str, str]]:
    rows = []
    for edge in graph.edges:
        if edge.kind in {EdgeKind.INHERITS, EdgeKind.IMPLEMENTS}:
            assert edge.confidence == EdgeConfidence.INFERRED
            assert graph.nodes[edge.target_id].origin == NodeOrigin.SOURCE
            rows.append((edge.source_id, edge.kind.value, edge.target_id))
    return sorted(rows)


@pytest.mark.parametrize("single", [True, False])
def test_changing_declared_kind_changes_only_that_relationship(
    tmp_path: Path, single: bool
) -> None:
    body = " Marker {} interface More {} class Item : Marker, More {} struct Point : More {}"
    before = _parse(tmp_path, "class" + body, single=single)
    after = _parse(tmp_path, "interface" + body, single=single)
    unchanged = [
        ("Main:Item", "implements", "Main:More"),
        ("Main:Point", "implements", "Main:More"),
    ]
    assert _bases(before) == sorted([("Main:Item", "inherits", "Main:Marker"), *unchanged])
    assert _bases(after) == sorted([("Main:Item", "implements", "Main:Marker"), *unchanged])
    diff = QueryEngine.from_graph(after).diff_against(QueryEngine.from_graph(before))
    for change, kind in (("removed", "inherits"), ("added", "implements")):
        (edge,) = diff["edges"][change]
        assert (edge["source"], edge["kind"], edge["target"]) == ("Main:Item", kind, "Main:Marker")


def test_interface_inherits_all_bases_and_class_implements_constructed_type(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path,
        "namespace N; interface A {} interface B<T> {} interface Both : A, /* next */ B<int> {} "
        "class IParent(int x) {} class Child(int x) : IParent(x), Both {} "
        "class More : B<string> {}",
    )
    assert _bases(graph) == [
        ("Main:N.Both", "inherits", "Main:N.A"),
        ("Main:N.Both", "inherits", "Main:N.B"),
        ("Main:N.Child", "implements", "Main:N.Both"),
        ("Main:N.Child", "inherits", "Main:N.IParent"),
        ("Main:N.More", "implements", "Main:N.B"),
    ]


@pytest.mark.parametrize(
    ("directive", "base"),
    [
        ("using Lib;", "Marker"),
        ("using T = Lib.Marker;", "T"),
        ("using L = global::Lib;", "L.Marker"),
        ("using L = Lib;", "L::Marker"),
        ("", "global::Lib.Marker"),
        ("", "Lib.Marker"),
    ],
)
def test_moving_an_inspected_declaration_preserves_import_binding(
    tmp_path: Path, directive: str, base: str
) -> None:
    source = f"namespace N {{ {directive} class Item : {base} {{}} }} "
    marker = "namespace Lib { interface Marker {} }"
    other = "namespace Other { class Marker {} }"
    local = _parse(tmp_path, source + marker + other, single=True)
    moved = _parse(tmp_path, source, Interface=marker, Decoy=other)
    assert _bases(local) == [("Main:N.Item", "implements", "Main:Lib.Marker")]
    assert _bases(moved) == [("Main:N.Item", "implements", "Interface:Lib.Marker")]


def test_later_global_using_and_local_file_scoped_alias_select_different_bases(
    tmp_path: Path,
) -> None:
    graph = _parse(
        tmp_path,
        "namespace N; using T = Types.Base; class Item : T {}",
        Other="namespace N; class Peer : T {}",
        Types="namespace Types { interface Marker {} class Base {} }",
        Z="global using T = global::Types.Marker;",
    )
    assert _bases(graph) == [
        ("Main:N.Item", "inherits", "Types:Types.Base"),
        ("Other:N.Peer", "implements", "Types:Types.Marker"),
    ]


def test_nearest_declaration_shadows_import_without_redirecting_explicit_name(
    tmp_path: Path,
) -> None:
    graph = _parse(
        tmp_path,
        "using Lib; namespace N { class Outer { class Marker {} class Inner : Marker {} "
        "class Explicit : global::Marker {} } class Peer : Marker {} } "
        "interface Marker {} namespace Lib { class Marker {} }",
        single=True,
    )
    assert _bases(graph) == [
        ("Main:N.Outer.Explicit", "implements", "Main:Marker"),
        ("Main:N.Outer.Inner", "inherits", "Main:N.Outer.Marker"),
        ("Main:N.Peer", "implements", "Main:Marker"),
    ]
    engine = QueryEngine.from_graph(graph)
    restored = QueryEngine.from_snapshot(engine.to_snapshot())
    assert not any(restored.diff_against(engine)["edges"].values())


def test_partial_type_bases_keep_their_declaration_scopes(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path,
        "namespace N { using T = Lib.Base; partial class Bag : T {} } "
        "namespace N { using T = Lib.A; partial class Bag : T {} }",
        Part="namespace N { using T = Lib.B; partial class Bag : T {} }",
        Lib="namespace Lib { class Base {} interface A {} interface B {} }",
    )
    assert _bases(graph) == [
        ("Main:N.Bag", "implements", "Lib:Lib.A"),
        ("Main:N.Bag", "inherits", "Lib:Lib.Base"),
        ("Part:N.Bag", "implements", "Lib:Lib.B"),
    ]
    raw = dict(graph.nodes["Main:N.Bag"].attributes)["csharp_bases"]
    assert json.loads(str(raw)) == ["T", "T"]


def test_missing_base_on_an_earlier_part_still_blocks_overload_selection(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path,
        "namespace N { using T = Missing.Base; partial class Bag : T {} } "
        "namespace N { partial class Bag { void Add(int x) {} void Add(int x, int y = 0) {} "
        "void Run(){ Add(1); } } }",
    )
    attrs = dict(graph.nodes["Main:N.Bag"].attributes)
    assert attrs["csharp_optional_base_alias"] and json.loads(str(attrs["csharp_bases"])) == ["T"]
    assert _bases(graph) == []
    (call,) = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert graph.nodes[call.target_id].origin == NodeOrigin.PROXY


@pytest.mark.parametrize("extra", ["", "class E : Outer.A {}"])
def test_file_local_type_and_its_nested_members_stay_in_their_file(
    tmp_path: Path, extra: str
) -> None:
    graph = _parse(
        tmp_path,
        "file interface Marker {} class C : Marker {} file class Outer { public interface A {} }",
        Other="class Marker {} class D : Marker {} " + extra,
    )
    assert _bases(graph) == [
        ("Main:C", "implements", "Main:Marker"),
        ("Other:D", "inherits", "Other:Marker"),
    ]


def test_namespace_directives_resolve_once_per_body(tmp_path: Path) -> None:
    source = "namespace A { interface Marker {} } namespace B {} "
    source += "".join(f"namespace N{i} {{ using A; using B; " for i in range(10))
    source += "class Item : Marker {}" + " }" * 10
    graph, _ = count_work(lambda: _parse(tmp_path, source, single=True), max_work=100_000)
    (edge,) = _bases(graph)
    assert edge[1:] == ("implements", "Main:A.Marker")


@pytest.mark.parametrize("same_scope", [True, False])
def test_directives_see_outer_aliases_and_ignore_sibling_aliases(
    tmp_path: Path, same_scope: bool
) -> None:
    alias = "using T = Lib;"
    namespace = "namespace N {"
    prefix = namespace + alias if same_scope else alias + namespace
    source = prefix + " using G = T.Marker; class Item : G {} }"
    graph = _parse(tmp_path, source, Lib="namespace Lib { interface Marker {} }")
    expected = [] if same_scope else [("Main:N.Item", "implements", "Lib:Lib.Marker")]
    assert _bases(graph) == expected


def test_split_interface_retains_each_part_and_rejects_a_duplicate_declaration(
    tmp_path: Path,
) -> None:
    source = "namespace N; class Item : Marker {}"
    part = "namespace N; partial interface Marker {}"
    split = _parse(tmp_path, source, A=part, B=part)
    assert _bases(split) == [
        ("Main:N.Item", "implements", "A:N.Marker"),
        ("Main:N.Item", "implements", "B:N.Marker"),
    ]
    duplicate = _parse(tmp_path, source, A=part, B=part.replace("partial ", ""))
    assert _bases(duplicate) == []


def test_arity_collision_in_one_graph_id_cannot_mislabel_a_class_as_an_interface(
    tmp_path: Path,
) -> None:
    source = "class Item : Marker<int> {}"
    distinct = _parse(tmp_path, source, A="interface Marker<T> {}", B="class Marker {}")
    assert _bases(distinct) == [("Main:Item", "implements", "A:Marker")]
    collision = _parse(tmp_path, source + "interface Marker<T> {} class Marker {}", single=True)
    assert _bases(collision) == []


@pytest.mark.parametrize("visibility", ["protected", "private"])
def test_inherited_nested_type_can_shadow_a_namespace_type(tmp_path: Path, visibility: str) -> None:
    graph = _parse(
        tmp_path,
        "class Marker {} class Outer : Base { class Item : Marker {} }",
        Other=f"class Base {{ {visibility} interface Marker {{}} }}",
    )
    expected = (
        ("Main:Outer.Item", "implements", "Other:Base.Marker")
        if visibility == "protected"
        else ("Main:Outer.Item", "inherits", "Main:Marker")
    )
    assert _bases(graph) == [("Main:Outer", "inherits", "Other:Base"), expected]


@pytest.mark.parametrize(
    "source",
    [
        "class C : Marker {}",
        "using A; using B; class C : Marker {}",
        "using Marker = Missing.Marker; class C : Marker {}",
        "using A; using Missing; class C : Marker {}",
        "using A; class C : Marker<int> {}",
        "class C : Unrelated.Marker {}",
        "class C : A.Outer.Hidden {}",
        "class C : FileMarker {}",
        "using A; class C<Marker> : Marker {}",
    ],
)
def test_uninspected_or_ambiguous_base_does_not_bind_a_namesake(
    tmp_path: Path, source: str
) -> None:
    graph = _parse(
        tmp_path,
        source,
        A="namespace A { interface Marker {} class Outer { interface Hidden {} } }",
        B="namespace B { class Marker {} } file interface FileMarker {}",
    )
    assert _bases(graph) == []
    raw = dict(graph.nodes["Main:C"].attributes)["csharp_bases"]
    assert json.loads(str(raw)) == [source.partition(" : ")[2].removesuffix(" {}")]


def test_protected_base_overload_and_same_file_constructor_retain_their_sites(
    tmp_path: Path,
) -> None:
    graph = _parse(
        tmp_path,
        "namespace N; class Item : IParent, Marker { public Item() {} void Add(string x) {} "
        "void Run(){ Add(1, 2); var x = new Item(); } }",
        Base="namespace N; class IParent { protected void Add(int x, int y) {} } "
        "interface Marker {}",
    )
    assert _bases(graph) == [
        ("Main:N.Item", "implements", "Base:N.Marker"),
        ("Main:N.Item", "inherits", "Base:N.IParent"),
    ]
    calls = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert all(edge.location and edge.confidence == EdgeConfidence.INFERRED for edge in calls)
    assert sorted((edge.source_id, edge.target_id) for edge in calls) == [
        ("Main:N.Item.Run", "Base:N.IParent.Add"),
        ("Main:N.Item.Run", "Main:N.Item.Item"),
    ]


@pytest.mark.parametrize("extra", ["", "using Decoy;", "using Missing;"])
def test_protected_lookup_uses_the_resolved_direct_base(tmp_path: Path, extra: str) -> None:
    base = "class Base { protected void Add(int x, int y) {} }"
    graph = _parse(
        tmp_path,
        f"namespace N {{ using Lib; {extra} class Bag : Base {{ "
        "void Add(string x) {} void Run() { Add(1, 2); } } }",
        Lib="namespace Lib { " + base + " }",
        Other="namespace Decoy { " + base + " } " + base,
    )
    (call,) = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert call.source_id == "Main:N.Bag.Run" and call.location
    if extra:
        assert _bases(graph) == []
        assert graph.nodes[call.target_id].origin == NodeOrigin.PROXY
    else:
        assert _bases(graph) == [("Main:N.Bag", "inherits", "Lib:Lib.Base")]
        assert call.target_id == "Lib:Lib.Base.Add" and call.confidence == EdgeConfidence.INFERRED


@pytest.mark.parametrize(
    "source",
    [
        "interface Base {} class Outer { class Base { public void Add(string x) {} } "
        "class Item : Base { METHODS } }",
        "class Base { public void Add(string x) {} } partial class Item : Base {} "
        "partial class Item { METHODS }",
    ],
)
def test_a_class_base_blocks_the_optional_tie_even_with_an_interface_namesake(
    tmp_path: Path, source: str
) -> None:
    methods = 'void Add(int x) {} void Add(int x, int y = 0) {} void Run(){ Add("x"); }'
    graph = _parse(tmp_path, source.replace("METHODS", methods))
    (call,) = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert graph.nodes[call.target_id].origin == NodeOrigin.PROXY


def _context(graph: CodeGraph, method: str) -> int:
    attributes = dict(graph.nodes[method].attributes)
    return json.loads(str(attributes["csharp_optional_signature"]))["context"]


def test_signature_context_survives_movement_but_separates_same_file_parts(tmp_path: Path) -> None:
    bag = (
        "partial class Bag { void One(int x) {} } "
        "partial class Bag { void Two(int x) {} void Peer() {} }"
    )
    before = _parse(tmp_path, bag + " class Other {}")
    lines = _parse(tmp_path, "\n\n" + bag + " class Other {}")
    diff = QueryEngine.from_graph(lines).diff_against(QueryEngine.from_graph(before))
    assert not any(diff["nodes"].values())
    reordered = _parse(tmp_path, "class Other {} " + bag)
    moved = _parse(tmp_path, "class Other {}", Bag=bag)
    for graph, module in ((before, "Main"), (reordered, "Main"), (moved, "Bag")):
        assert _context(graph, f"{module}:Bag.One") == _context(before, "Main:Bag.One")
        assert _context(graph, f"{module}:Bag.Two") == _context(before, "Main:Bag.Two")
        assert _context(graph, f"{module}:Bag.Two") == _context(graph, f"{module}:Bag.Peer")
        assert _context(graph, f"{module}:Bag.One") != _context(graph, f"{module}:Bag.Two")
