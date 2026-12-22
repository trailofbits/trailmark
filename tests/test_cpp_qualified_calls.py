"""Qualified namespace calls must respect local scope and macro qualification."""

from pathlib import Path

import pytest

from trailmark.models.edges import EdgeKind
from trailmark.models.nodes import NodeKind
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine


@pytest.mark.mutation_fast
def test_literal_namespace_call_prefers_nearest_owner_and_honors_global_root(
    tmp_path: Path,
) -> None:
    path = tmp_path / "sample.cpp"
    path.write_text(
        "namespace detail { int value() { return 1; } }\n"
        "namespace outer {\n"
        " namespace detail { int value() { return 2; } }\n"
        " struct Box { int get() { return detail::value() + ::detail::value(); } };\n"
        "}\n"
    )
    graph = parse_file(str(path), "cpp", strict=True)
    sites = QueryEngine.from_graph(graph).call_sites("sample:outer.Box.get")
    assert [site["bindings"] for site in sites] == [
        [{"target_id": key, "confidence": "inferred"}]
        for key in ("sample:outer.detail.value", "sample:detail.value")
    ]
    assert [site["location"]["start_line"] for site in sites] == [4, 4]


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    "extra",
    [
        "namespace detail { int value(int x) { return x; } }",
        "namespace detail { int value(int x); }",
        "namespace outer { namespace detail { int other() { return 1; } } }",
        "namespace outer { namespace detail = external; }",
        "namespace outer { using detail = Other; }",
        "namespace outer { struct detail { static int value(); }; }",
    ],
)
def test_competing_names_do_not_select_global_function(tmp_path: Path, extra: str) -> None:
    path = tmp_path / "sample.cpp"
    path.write_text(
        "namespace detail { int value() { return 1; } }\n"
        f"{extra}\nnamespace outer {{ int get() {{ return detail::value(); }} }}\n"
    )
    graph = parse_file(str(path), "cpp", strict=True)
    (site,) = QueryEngine.from_graph(graph).call_sites("sample:outer.get")
    assert site["bindings"][0]["target_id"].startswith("proxy.")


@pytest.mark.mutation_fast
@pytest.mark.parametrize("replacement", ["::call", "::_##call", "os::call", "call"])
def test_qualifying_macro_cannot_invent_method_recursion(tmp_path: Path, replacement: str) -> None:
    include = tmp_path / "include" / "detail"
    include.mkdir(parents=True)
    (include / "wrapper.h").write_text(f"#define SYSTEM(call) {replacement}\n")
    (tmp_path / "sample.cpp").write_text(
        '#include "detail/wrapper.h"\nstruct File { int close() { return SYSTEM(close()); } };\n'
    )
    graph = parse_directory(str(tmp_path), "cpp", strict=True)
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert len(calls) == 2
    inner = next(e for e in calls if dict(e.attributes).get("bare_name") == "close")
    if replacement == "call":
        assert inner.target_id == inner.source_id
    else:
        assert graph.nodes[inner.target_id].kind == NodeKind.PROXY
        assert inner.confidence.value == "uncertain"


def test_unincluded_wrapper_does_not_hide_an_ordinary_nested_call(tmp_path: Path) -> None:
    (tmp_path / "other.h").write_text("#define CHECK(call) ::call\n")
    (tmp_path / "sample.cpp").write_text(
        "int CHECK(int n) { return n; }\nint item() { return 1; }\n"
        "int run() { return CHECK(item()); }\n"
    )
    graph = parse_directory(str(tmp_path), "cpp", strict=True)
    targets = [graph.nodes[e.target_id].name for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert sorted(targets) == ["CHECK", "item"]


@pytest.mark.mutation_fast
def test_inline_namespace_overload_competes_only_in_its_parent(tmp_path: Path) -> None:
    path = tmp_path / "sample.cpp"
    path.write_text(
        "namespace detail { int value(int x) { return x; } }\n"
        "namespace detail { inline namespace v2 { int value(double x) { return 2; } } }\n"
        "namespace other { int value(int x) { return x; } }\n"
        "int run() { return detail::value(1.5) + detail::v2::value(2) + other::value(3); }\n"
    )
    graph = parse_file(str(path), "cpp", strict=True)
    calls = QueryEngine.from_graph(graph).call_sites("sample:run")
    ambiguous, explicit, unrelated = [site["bindings"][0]["target_id"] for site in calls]
    assert graph.nodes[ambiguous].kind == NodeKind.PROXY
    assert explicit == "sample:detail.v2.value"
    assert unrelated == "sample:other.value"


@pytest.mark.mutation_fast
@pytest.mark.parametrize("replacement", ["::call", "0", "#call", '"call"', ":: /* root */ call"])
def test_wrapped_qualified_call_never_guesses_a_nearer_target(
    tmp_path: Path, replacement: str
) -> None:
    path = tmp_path / "sample.cpp"
    path.write_text(
        "namespace detail { int value(int x) { return x; } }\n"
        f"#define system_call(call) {replacement}\n"
        "namespace outer {\n"
        " namespace detail { int value(int x) { return 2; } }\n"
        " auto run() { return system_call(/* argument */ detail::value(1)); }\n"
        "}\n"
    )
    graph = parse_file(str(path), "cpp")
    _, inner = QueryEngine.from_graph(graph).call_sites("sample:outer.run")
    assert inner["syntax"] == "detail::value(1)"
    assert graph.nodes[inner["bindings"][0]["target_id"]].kind == NodeKind.PROXY


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    "header",
    [
        "#define value alternate",
        "#define value(x) alternate(x)",
        "namespace detail { int value(double); }",
    ],
)
def test_only_prior_quoted_includes_can_block_a_qualified_call(tmp_path: Path, header: str) -> None:
    (tmp_path / "choices.hpp").write_text(f"{header}\n")
    (tmp_path / "sample.cpp").write_text(
        "namespace detail { int value(int x) { return x; } }\n"
        "int before() { return detail::value(1); }\n"
        '#include "choices.hpp"\n'
        "int after() { return detail::value(1.5); }\n"
    )
    graph = parse_directory(str(tmp_path), "cpp", strict=True)
    before, after = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert graph.nodes[before.target_id].kind == NodeKind.FUNCTION
    assert graph.nodes[after.target_id].kind == NodeKind.PROXY


@pytest.mark.mutation_fast
def test_local_quoted_header_wins_and_can_undefine_an_alias(tmp_path: Path) -> None:
    sibling = tmp_path / "sibling"
    sibling.mkdir()
    (sibling / "choices.hpp").write_text("#define value alternate\n")
    (tmp_path / "choices.hpp").write_text("#undef value\n")
    (tmp_path / "sample.cpp").write_text(
        "namespace detail { int value(int x) { return x; } }\n"
        "#define value alternate\n"
        '#include "choices.hpp"\n'
        "#if (0)\n#define value other\n"
        "int unused() { return detail::value(1); }\n"
        "#else\nint active() { return detail::value(2); }\n#endif\n"
    )
    graph = parse_directory(str(tmp_path), "cpp", strict=True)
    unused, active = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert graph.nodes[unused.target_id].kind == NodeKind.PROXY
    assert graph.nodes[active.target_id].kind == NodeKind.FUNCTION


def test_unbound_macros_keep_distinct_file_local_proxies(tmp_path: Path) -> None:
    for name in ("one", "two"):
        (tmp_path / f"{name}.cpp").write_text(
            f"#define SYSTEM(call) ::call\nint {name}() {{ return SYSTEM(item()); }}\n"
        )
    (tmp_path / "other.cpp").write_text("int SYSTEM(int x) { return x; }\n")
    graph = parse_directory(str(tmp_path), "cpp", strict=True)
    macros = {
        edge.target_id
        for edge in graph.edges
        if edge.kind == EdgeKind.CALLS and dict(edge.attributes).get("bare_name") == "SYSTEM"
    }
    assert len(macros) == 2
    assert all(graph.nodes[target].kind == NodeKind.PROXY for target in macros)


@pytest.mark.mutation_fast
@pytest.mark.parametrize("included", [True, False])
def test_wrapper_definition_and_undef_are_position_dependent(
    tmp_path: Path, included: bool
) -> None:
    define = "#define SYSTEM(call) ::call\n"
    if included:
        (tmp_path / "wrapper.hpp").write_text(define)
        define = '#include "wrapper.hpp"\n'
    (tmp_path / "sample.cpp").write_text(
        "int SYSTEM(int x) { return x; }\nint item() { return 1; }\n"
        "int before() { return SYSTEM(item()); }\n"
        f"{define}"
        "int active() { return SYSTEM(item()); }\n"
        "#undef SYSTEM\n"
        "int after() { return SYSTEM(item()); }\n"
        "#define THROW(x) throw x\n"
        "void raise_error() { THROW(item()); }\n"
    )
    graph = parse_directory(str(tmp_path), "cpp", strict=True)
    engine = QueryEngine.from_graph(graph)
    for owner in ("before", "active", "after", "raise_error"):
        caller = next(unit for unit in graph.nodes.values() if unit.name == owner)
        outer, inner = engine.call_sites(caller.id)
        target = graph.nodes[inner["bindings"][0]["target_id"]]
        if owner == "active":
            assert target.kind == NodeKind.PROXY
            assert graph.nodes[outer["bindings"][0]["target_id"]].kind == NodeKind.PROXY
        else:
            assert target.name == "item"
            if owner != "raise_error":
                assert graph.nodes[outer["bindings"][0]["target_id"]].name == "SYSTEM"


@pytest.mark.mutation_fast
def test_more_arguments_than_a_visible_fixed_signature_stay_unresolved(tmp_path: Path) -> None:
    path = tmp_path / "sample.cpp"
    path.write_text(
        "int put(int x) { return x; }\n"
        "namespace ns { int put(int x) { return x; } }\n"
        "void run() { put(1); put(1, 2); ns::put(1); ns::put(1, 2); }\n"
    )
    for graph in (
        parse_file(str(path), "cpp", strict=True),
        parse_directory(str(tmp_path), "cpp", strict=True),
    ):
        engine = QueryEngine.from_graph(graph)
        module = next(u.id for u in graph.nodes.values() if u.kind == NodeKind.MODULE)
        owner = f"{module}:run"
        sites = engine.call_sites(owner)
        assert [len(site["arguments"]) for site in sites] == [1, 2, 1, 2]
        targets = [site["bindings"][0]["target_id"] for site in sites]
        assert targets[0::2] == [f"{module}:put", f"{module}:ns.put"]
        assert all(graph.nodes[k].kind == NodeKind.PROXY for k in targets[1::2])
        assert QueryEngine.from_snapshot(engine.to_snapshot()).call_sites(owner) == sites


@pytest.mark.mutation_fast
def test_cpp_parameter_count_includes_unnamed_defaults_and_skips_packs(tmp_path: Path) -> None:
    path = tmp_path / "sample.cpp"
    path.write_text(
        "void fixed(int, int n = 1) {}\n"
        "void many(int x, ...) {}\n"
        "template<class... T> void unpack(T... xs) {}\n"
        "void run() { fixed(1); fixed(1, 2); fixed(1, 2, 3); many(1, 2); unpack(1, 2); }\n"
    )
    graph = parse_file(str(path), "cpp", strict=True)
    sites = QueryEngine.from_graph(graph).call_sites("sample:run")
    targets = [site["bindings"][0]["target_id"] for site in sites]
    assert targets[:2] == ["sample:fixed", "sample:fixed"]
    assert graph.nodes[targets[2]].kind == NodeKind.PROXY
    assert targets[3:] == ["sample:many", "sample:unpack"]
