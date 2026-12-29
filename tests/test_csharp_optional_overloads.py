"""The supplied-parameter tie is useful without guessing argument types."""

from pathlib import Path

import pytest

from tests.parse_work import count_work
from trailmark.models.edges import CodeEdge, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeOrigin
from trailmark.parse import parse_directory
from trailmark.query.api import QueryEngine


def _parse(
    tmp_path: Path, methods: str, call: str = 'Add("x");', prefix: str = "", base: str = ""
) -> tuple[CodeGraph, CodeEdge]:
    source = tmp_path / "Example.cs"
    source.write_text(
        prefix
        + " namespace N { class Bag "
        + base
        + " { "
        + methods
        + " void Run() { "
        + call
        + " } } }"
    )
    graph = parse_directory(str(tmp_path), "c_sharp", strict=True)
    assert not graph.parse_diagnostics
    calls = [
        e
        for e in graph.edges
        if e.kind == EdgeKind.CALLS and not dict(e.attributes).get("deferred")
    ]
    assert len(calls) == 1
    return graph, calls[0]


@pytest.mark.mutation_fast
def test_exact_supplied_signature_wins_over_default_substitution(tmp_path: Path) -> None:
    graph, call = _parse(tmp_path, "void Add(string x) {} void Add(string x, int n = 0) {}")
    target = graph.nodes[call.target_id]
    assert target.origin != NodeOrigin.PROXY and len(target.parameters) == 1
    assert call.confidence.value == "inferred" and call.location is not None
    engine = QueryEngine.from_graph(graph)
    assert any(n["id"] == call.source_id for n in engine.callers_of(target.id))


def test_zero_arguments_selects_declared_zero_parameter_method(tmp_path: Path) -> None:
    graph, call = _parse(tmp_path, "void Add() {} void Add(int n = 0) {}", "Add();")
    assert graph.nodes[call.target_id].origin != NodeOrigin.PROXY
    assert not graph.nodes[call.target_id].parameters


@pytest.mark.mutation_fast
@pytest.mark.parametrize(("call", "arity"), [('Add("x");', 1), ('Add(1, "x");', 2)])
def test_positional_count_can_exclude_inapplicable_overloads(
    tmp_path: Path, call: str, arity: int
) -> None:
    graph, edge = _parse(tmp_path, "void Add(string x) {} void Add(int n, string x) {}", call)
    assert edge.confidence.value == "inferred"
    assert len(graph.nodes[edge.target_id].parameters) == arity
    (site,) = QueryEngine.from_graph(graph).call_sites(edge.source_id)
    assert site["bindings"][0]["target_id"] == edge.target_id


@pytest.mark.mutation_fast
@pytest.mark.parametrize("call", ["Add();", 'Add(1, "x");'])
def test_impossible_arity_cannot_bind_to_local_namesake(tmp_path: Path, call: str) -> None:
    (graph, edge), _ = count_work(
        lambda: _parse(tmp_path, "void Add(string x) {}", call, base=": ExternalBase"),
        max_work=100_000,
    )
    assert graph.nodes[edge.target_id].origin == NodeOrigin.PROXY


@pytest.mark.mutation_fast
@pytest.mark.parametrize(("visibility", "blocked"), [("protected", True), ("private", False)])
def test_inspected_inherited_overload_can_retract_false_recursion(
    tmp_path: Path, visibility: str, blocked: bool
) -> None:
    (tmp_path / "Base.cs").write_text(
        f"namespace N {{ class Base {{ {visibility} void Add(object x) {{}} }} }}"
    )
    argument = "(object)item" if blocked else "item"
    (tmp_path / "Bag.cs").write_text(
        "namespace N.Inner { class Bag : Base { "
        f"public void Add(string item) {{ Add({argument}); }} }} }}"
    )
    graph = parse_directory(str(tmp_path), "c_sharp", strict=True)
    (edge,) = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    if blocked:
        assert graph.nodes[edge.target_id].origin == NodeOrigin.PROXY
    else:
        assert edge.source_id == edge.target_id


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    "methods,call",
    [
        ("void Add(object x) {} void Add(string x, int n = 0) {}", 'Add("x");'),
        ("void Add(string x) {} void Add(int x) {}", 'Add("x");'),
        ("void Add(string x, int n = 0) {} void Add(string x, bool b = false) {}", 'Add("x");'),
        ("void Add(string x) {} void Add(string x, params int[] rest) {}", 'Add("x");'),
        ("void Add<T>(string x) {} void Add(string x, int n = 0) {}", 'Add("x");'),
        ("void Add(string x) {} void Add(string x, int n = 0) {}", 'Add(x: "x");'),
        ("void Add(string x) {} void Add(string x, int n = 0) {}", 'Add<int>("x");'),
        ("void Add(ref string x) {} void Add(string x, int n = 0) {}", 'Add("x");'),
        ("public virtual void Add(string x) {} void Add(string x, int n = 0) {}", 'Add("x");'),
        ("void Add(string x) {} static void Add(string x, int n = 0) {}", 'Add("x");'),
    ],
)
def test_unmodeled_overload_comparisons_stay_uncertain(
    tmp_path: Path, methods: str, call: str
) -> None:
    graph, edge = _parse(tmp_path, methods, call)
    assert graph.nodes[edge.target_id].origin == NodeOrigin.PROXY


@pytest.mark.mutation_fast
def test_unseen_or_class_base_can_supply_the_applicable_overload(tmp_path: Path) -> None:
    graph, call = _parse(
        tmp_path,
        "void Add(int x) {} void Add(int x, int n = 0) {}",
        base=": Base",
        prefix="class Base { public void Add(string x) {} }",
    )
    assert graph.nodes[call.target_id].origin == NodeOrigin.PROXY


@pytest.mark.mutation_fast
def test_inspected_interface_base_allows_own_method_family(tmp_path: Path) -> None:
    graph, call = _parse(
        tmp_path,
        "void Add(string x) {} void Add(string x, int n = 0) {}",
        prefix="namespace N { interface Marker {} }",
        base=": Marker",
    )
    assert graph.nodes[call.target_id].origin != NodeOrigin.PROXY
    assert len(graph.nodes[call.target_id].parameters) == 1


@pytest.mark.mutation_fast
def test_base_alias_cannot_masquerade_as_inspected_interface(tmp_path: Path) -> None:
    graph, call = _parse(
        tmp_path,
        "void Add(int x) {} void Add(int x, int n = 0) {}",
        prefix="using Marker = Other; class Other { public void Add(string x) {} } "
        "namespace N { interface Marker {} }",
        base=": Marker",
    )
    assert graph.nodes[call.target_id].origin == NodeOrigin.PROXY


def test_directory_merge_retracts_incomplete_partial_family(tmp_path: Path) -> None:
    (tmp_path / "A.cs").write_text(
        "namespace N { partial class Bag { void Add(string x) {} "
        'void Add(string x, int n = 0) {} void Run() { Add("x"); } } }'
    )
    (tmp_path / "B.cs").write_text("namespace N { partial class Bag { void Add(object x) {} } }")
    graph = parse_directory(str(tmp_path), "c_sharp", strict=True)
    call = next(e for e in graph.edges if e.kind == EdgeKind.CALLS)
    assert graph.nodes[call.target_id].origin == NodeOrigin.PROXY


def test_directory_merge_retracts_later_global_base_alias(tmp_path: Path) -> None:
    (tmp_path / "A.cs").write_text(
        "namespace N { interface Marker {} class Bag : Marker { "
        "void Add(string x) {} void Add(string x, int n = 0) {} "
        'void Run() { Add("x"); } } }'
    )
    (tmp_path / "B.cs").write_text("global using Marker = ExternalBase;")
    graph = parse_directory(str(tmp_path), "c_sharp", strict=True)
    call = next(e for e in graph.edges if e.kind == EdgeKind.CALLS)
    assert graph.nodes[call.target_id].origin == NodeOrigin.PROXY


def test_same_file_partial_fragments_with_different_type_alias_contexts_stay_uncertain(
    tmp_path: Path,
) -> None:
    (tmp_path / "A.cs").write_text(
        "namespace N { using T = System.Object; partial class Bag { void Add(T x) {} } } "
        "namespace N { using T = System.String; partial class Bag { "
        'void Add(T x, int n = 0) {} void Run() { Add("x"); } } }'
    )
    graph = parse_directory(str(tmp_path), "c_sharp", strict=True)
    call = next(e for e in graph.edges if e.kind == EdgeKind.CALLS)
    assert graph.nodes[call.target_id].origin == NodeOrigin.PROXY


@pytest.mark.mutation_fast
def test_nested_class_base_prevents_outer_family_fallback(tmp_path: Path) -> None:
    (tmp_path / "A.cs").write_text(
        "class Base { public void Add(string x) {} } "
        "class Outer { static void Add(string x) {} static void Add(string x, int n = 0) {} "
        'class Inner : Base { void Run() { Add("x"); } } }'
    )
    graph = parse_directory(str(tmp_path), "c_sharp", strict=True)
    call = next(e for e in graph.edges if e.kind == EdgeKind.CALLS)
    assert graph.nodes[call.target_id].origin == NodeOrigin.PROXY


@pytest.mark.mutation_fast
def test_explicit_interface_implementation_is_not_a_bare_name_candidate(tmp_path: Path) -> None:
    (tmp_path / "A.cs").write_text(
        "interface I { void M(int x); } class C : I { void I.M(int x) {} "
        "void M(int x,int y=0) {} void Run(){ M(1); } }"
    )
    graph = parse_directory(str(tmp_path), "c_sharp", strict=True)
    call = next(e for e in graph.edges if e.kind == EdgeKind.CALLS)
    assert graph.nodes[call.target_id].origin == NodeOrigin.PROXY


def test_overload_priority_attribute_blocks_the_optional_default_tie(tmp_path: Path) -> None:
    graph, call = _parse(
        tmp_path,
        "void Add(string x) {} [OverloadResolutionPriority(1)] void Add(string x, int n = 0) {}",
    )
    assert graph.nodes[call.target_id].origin == NodeOrigin.PROXY
    longer = next(u for u in graph.nodes.values() if u.name == "Add" and len(u.parameters) == 2)
    assert "csharp_optional_signature" not in dict(longer.attributes)


@pytest.mark.mutation_fast
@pytest.mark.parametrize("same_file", [True, False])
def test_derived_method_cannot_hide_an_applicable_base_arity(
    tmp_path: Path, same_file: bool
) -> None:
    parent = (
        "namespace N { class Parent { protected void Add(int i) {} "
        "protected void Add(int i, int j) {} protected void Add(int i,int j,int k) {} } }"
    )
    if not same_file:
        (tmp_path / "Parent.cs").write_text(parent)
    graph, call = _parse(
        tmp_path, "void Add(string s) {}", "Add(1, 2);", parent if same_file else "", ": Parent"
    )
    target = graph.nodes[call.target_id]
    assert target.origin == NodeOrigin.SOURCE
    assert "Parent.Add" in target.id and len(target.parameters) == 2
    assert call.confidence.value == "inferred"
    (site,) = QueryEngine.from_graph(graph).call_sites(call.source_id)
    assert site["bindings"][0]["target_id"] == target.id


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    "methods",
    [
        "private void Add(int x, int y) {}",
        "internal void Add(int x, int y) {}",
        "public virtual void Add(int x, int y) {}",
        "public static void Add(int x, int y) {}",
        "public void Add(int x, int y) {} public void Add(int x, string y) {}",
        "public void Add(int x, int y) {} public void Add(int x,int y,int z=0) {}",
        "public void Add(int x, int y) {} public void Add<T>(T x, int y) {}",
        "public void Add(params int[] args) {}",
    ],
)
def test_unmodeled_base_overloads_stay_unresolved(tmp_path: Path, methods: str) -> None:
    graph, edge = _parse(
        tmp_path, "void Add(string s) {}", "Add(1, 2);", f"class Base {{ {methods} }}", ": Base"
    )
    assert graph.nodes[edge.target_id].origin == NodeOrigin.PROXY


def test_later_global_using_alias_revokes_inherited_selection(tmp_path: Path) -> None:
    (tmp_path / "Global.cs").write_text("global using Parent = Other;")
    graph, edge = _parse(
        tmp_path,
        "void Add(string s) {}",
        "Add(1, 2);",
        "class Parent { protected void Add(int x, int y) {} }",
        ": Parent",
    )
    assert graph.nodes[edge.target_id].origin == NodeOrigin.PROXY


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    "kind,field,body,local",
    [
        ("class", "Item? item;", "Add(item);", True),
        ("class", "", "Item? item = null; Add(item);", True),
        ("struct", "", "Item item = default; Add(item);", True),
        ("struct", "Item? item;", "Add(item);", False),
        ("class", "Item item;", "object item = null; Add(item);", False),
        ("class", "Item item;", "var item = value; Add(item);", False),
        ("class", "Item item;", "if (value is object item) Add(item);", False),
        ("class", "Item item;", "System.Action<object> f = item => Add(item);", False),
    ],
)
def test_exact_local_type_can_rule_out_inherited_overload(
    tmp_path: Path, kind: str, field: str, body: str, local: bool
) -> None:
    graph, edge = _parse(
        tmp_path,
        field + " object value; void Add(Item x) {}",
        body,
        f"{kind} Item {{}} class Base {{ protected void Add(object x) {{}} }}",
        ": Base",
    )
    if local:
        assert graph.nodes[edge.target_id].origin == NodeOrigin.SOURCE
        assert "Bag.Add" in edge.target_id
        assert edge.confidence.value == "inferred"
    else:
        assert graph.nodes[edge.target_id].origin == NodeOrigin.PROXY


def test_optional_base_parameter_can_prevent_false_recursion(tmp_path: Path) -> None:
    graph, edge = _parse(
        tmp_path,
        "void Add(string s) {}",
        "Add((object)1);",
        "class Parent { protected void Add(object x, int extra = 0) {} }",
        ": Parent",
    )
    assert graph.nodes[edge.target_id].origin == NodeOrigin.PROXY


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    ("prefix", "base", "parameter", "body", "blocked"),
    [
        ("", "External<Item>", "string", "return Find(out Item? v) && Drop(v);", True),
        ("", "External< Item >", "string", "Item v = Get(); return Drop(v);", True),
        ("", "External<Item>", "Item", "return Find(out Item? v) && Drop(v);", False),
        ("", "External<Item>", "object", "return Find(out Item v) && Drop(v);", False),
        ("", "External<Item>", "string", "return Drop(key);", False),
        ("", "External<Item>", "string", "return Find(out string v) && Drop(v);", False),
        ("", "External<Item>", "string", "return Find(out var v) && Drop(v);", False),
        ("", "External<int>", "long", "int v = 0; return Drop(v);", False),
        (
            'partial class Item { public static implicit operator string(Item v) => ""; }',
            "External<Item>",
            "string",
            "return Find(out Item v) && Drop(v);",
            False,
        ),
        (
            'partial class Item { public static explicit operator string(Item v) => ""; }',
            "External<Item>",
            "string",
            "return Find(out Item v) && Drop(v);",
            True,
        ),
        (
            "class Base {} partial class Item : Base {}",
            "External<Item>",
            "Base",
            "Item v = Get(); return Drop(v);",
            False,
        ),
        (
            "interface Tag<T> {} "
            'partial class Item { public static implicit operator string(Item v) => ""; }',
            "Tag<Item>",
            "string",
            "return Find(out Item v) && Drop(v);",
            False,
        ),
    ],
)
def test_generic_base_challenges_only_apparent_recursion(
    tmp_path: Path, prefix: str, base: str, parameter: str, body: str, blocked: bool
) -> None:
    (tmp_path / "Item.cs").write_text("namespace N { partial class Item {} " + prefix + " }")
    (tmp_path / "Bag.cs").write_text(
        f"namespace N {{ class Bag : {base} {{ bool Drop({parameter} key) {{ {body} }} }} }}"
    )
    # Lookup must stop at the nearest declaration or exhaust the global namespace.
    graph, _ = count_work(
        lambda: parse_directory(str(tmp_path), "c_sharp", strict=True), max_work=50_000
    )
    (call,) = [
        e
        for e in graph.edges
        if e.kind == EdgeKind.CALLS and dict(e.attributes).get("bare_name") == "Drop"
    ]
    if blocked:
        assert graph.nodes[call.target_id].origin == NodeOrigin.PROXY
        assert call.confidence.value == "uncertain"
    else:
        assert call.target_id == call.source_id
