"""Direct calls through argument-preserving C macros."""

from pathlib import Path

import pytest

from trailmark.models import EdgeConfidence, EdgeKind, NodeKind
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def test_forwarding_header_preserves_call_site_and_arguments(tmp_path: Path) -> None:
    (tmp_path / "compare.h").write_text(
        "#ifndef COMPARE_H\n#define COMPARE_H\n#define compare(a, b) equal(a, b)\n#endif\n"
    )
    (tmp_path / "compare.c").write_text("int equal(int x, int y) { return x == y; }\n")
    (tmp_path / "main.c").write_text(
        "#define UNRELATED_H 1\n"
        '#include "compare.h"\n'
        "int next(void) { return 1; }\n"
        "int check(int x) { return compare(x, /* other */ next()); }\n"
    )
    graph = parse_directory(str(tmp_path), "c")
    calls = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert [edge.target_id for edge in calls] == [r"compare\.c:equal", r"main\.c:next"]
    assert calls[0].confidence == EdgeConfidence.INFERRED
    assert dict(calls[0].attributes) == {"macro_wrapper": "compare", "expansion_alias": "equal"}
    engine = QueryEngine.from_graph(graph)
    sites = engine.call_sites(r"main\.c:check")
    assert [s["syntax"] for s in sites] == ["compare(x, /* other */ next())", "next()"]
    assert [a["expression"] for a in sites[0]["arguments"]] == ["x", "next()"]
    assert sites[0]["bindings"] == [{"target_id": r"compare\.c:equal", "confidence": "inferred"}]
    assert sites[0]["location"]["start_line"] == 4
    restored = QueryEngine.from_snapshot(engine.to_snapshot())
    assert restored.call_sites(r"main\.c:check") == sites


def test_forwarded_name_obeys_lexical_shadowing(tmp_path: Path) -> None:
    path = tmp_path / "sample.c"
    path.write_text(
        "#define run(x) target(x)\n"
        "int target(int x) { return x; }\n"
        "int direct(void) { return run(1); }\n"
        "int parameter(int (*target)(int)) { return run(2); }\n"
        "int local(void) { int (*target)(int) = 0; return run(3); }\n"
    )
    graph = parse_file(str(path), "c")
    direct, parameter, local = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert direct.target_id == "sample:target"
    assert direct.confidence == EdgeConfidence.INFERRED
    for call in (parameter, local):
        assert graph.nodes[call.target_id].kind == NodeKind.PROXY
        assert call.confidence == EdgeConfidence.UNCERTAIN
        assert dict(call.attributes)["binding_blocked"] is True
        assert dict(call.attributes)["binding_reason"] == "lexical_callable"


def test_forwarding_requires_a_visible_definition_and_a_callable_target(tmp_path: Path) -> None:
    path = tmp_path / "sample.c"
    path.write_text(
        "int target(void) { return 1; }\n"
        "int before(void) { return run(); }\n"
        "#define run() target()\n"
        "#define width(x) sizeof(x)\n"
        "int after(void) { return run() + width(int); }\n"
    )
    graph = parse_file(str(path), "c")
    before, after, width = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert graph.nodes[before.target_id].name == "sample:run"
    assert after.target_id == "sample:target"
    assert graph.nodes[width.target_id].name == "sample:width"


def test_incomplete_argument_does_not_prove_a_macro_target(tmp_path: Path) -> None:
    path = tmp_path / "sample.c"
    path.write_text(
        "#define run(x) target(x)\n"
        "int target(int x) { return x; }\n"
        "int broken(void) { return run(1 + ); }\n"
    )
    graph = parse_file(str(path), "c")
    assert graph.parse_diagnostics
    (call,) = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert graph.nodes[call.target_id].name == "sample:run"
    assert call.confidence == EdgeConfidence.UNCERTAIN
    assert dict(call.attributes)["syntax_error_context"] is True
    assert "macro_wrapper" not in dict(call.attributes)


@pytest.mark.parametrize(("condition", "identity"), [("0", "x"), ("(0)", "(x)")])
def test_outer_macro_or_disabled_arm_can_prevent_forwarding(
    tmp_path: Path, condition: str, identity: str
) -> None:
    path = tmp_path / "sample.c"
    path.write_text(
        "int target(int x) { return x; }\n"
        "int run(int x) { return 0; }\n"
        "#define run(x) target(x)\n"
        f"#define IGNORE(x) 0\n#define STRING(x) #x\n#define KEEP(x) {identity}\n"
        "int discard(void) { return IGNORE(run(1)); }\n"
        "const char *stringify(void) { return STRING((run(2))); }\n"
        f"#if {condition}\nint disabled(void) {{ return run(3); }}\n"
        "#else\nint enabled(void) { return KEEP(run(4)); }\n#endif\n"
    )
    graph = parse_file(str(path), "c")
    engine = QueryEngine.from_graph(graph)
    for i, owner in enumerate(("discard", "stringify", "disabled", "enabled"), 1):
        site = next(s for s in engine.call_sites(f"sample:{owner}") if s["syntax"] == f"run({i})")
        (binding,) = site["bindings"]
        if owner == "enabled":
            assert binding == {
                "target_id": "sample:target",
                "confidence": "inferred",
                "conditional_guards": [{"expression": condition, "value": False}],
            }
        else:
            assert graph.nodes[binding["target_id"]].kind == NodeKind.PROXY
            assert binding["confidence"] == "uncertain"
            if owner == "disabled":
                assert binding["conditional_guards"] == [{"expression": condition, "value": True}]
            else:
                assert "conditional_guards" not in binding


@pytest.mark.parametrize("declaration", ["int (*target)(int);", "int target(int);"])
def test_forwarding_distinguishes_file_scope_pointer_and_prototype(
    tmp_path: Path, declaration: str
) -> None:
    (tmp_path / "other.c").write_text("int target(int x) { return x; }\n")
    (tmp_path / "sample.c").write_text(
        f"{declaration}\n#define run(x) target(x)\nint test(void) {{ return run(3); }}\n"
    )
    graph = parse_directory(str(tmp_path), "c")
    (call,) = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    if "*" in declaration:
        assert graph.nodes[call.target_id].kind == NodeKind.PROXY
        assert dict(call.attributes)["binding_blocked"] is True
    else:
        assert call.target_id == r"other\.c:target"


@pytest.mark.parametrize(
    "directives",
    [
        "#define run(x) target(x)\n#/**/undef run",
        "#define run(x) target(x)\n#define tar\\\nget(x) other(x)",
        '#define LIB_H 1\n#include "lib.h"',
        '#include "other.h"\n#include "lib.h"',
    ],
)
def test_split_directives_and_reused_include_guards_do_not_prove_a_wrapper(
    tmp_path: Path, directives: str
) -> None:
    (tmp_path / "lib.h").write_text(
        "#ifndef LIB_H\n#define LIB_H\n#define run(x) target(x)\n#endif\n"
    )
    (tmp_path / "other.h").write_text("#ifndef LIB_H\n#define LIB_H\n#endif\n")
    path = tmp_path / "sample.c"
    path.write_text(
        f"int target(int x) {{ return x; }}\n{directives}\nint test(void) {{ return run(1); }}\n"
    )
    graph = parse_file(str(path), "c")
    (call,) = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert graph.nodes[call.target_id].kind == NodeKind.PROXY


@pytest.mark.parametrize(
    "change", ["#undef run", "#define run(x) other(x)", "#define target(x) other(x)"]
)
def test_conditional_header_can_invalidate_a_prior_wrapper(tmp_path: Path, change: str) -> None:
    (tmp_path / "override.h").write_text(f"{change}\n")
    (tmp_path / "optional.h").write_text('#include "override.h"\n')
    path = tmp_path / "sample.c"
    path.write_text(
        "int target(int x) { return x; }\nint other(int x) { return 3; }\n"
        "#define run(x) target(x)\n"
        '#if 1\n#include "optional.h"\n#endif\n'
        "int test(void) { return run(1); }\n"
    )
    graph = parse_file(str(path), "c")
    (call,) = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert graph.nodes[call.target_id].name == "sample:run"


@pytest.mark.parametrize(
    "definition",
    [
        "#if FEATURE\n#define run(x,y) target(x,y)\n#endif",
        "#define run(x,y) target(x,y)\n#undef run",
        "#define run(x,y) target(x,y)\n#define run(x,y) target(x,y)",
        "#define run(x,y) target(y,x)",
        "#define run(x,y) target(x,x)",
        "#define run(x,y) target(x,y) + 1",
        "#define run(x,y) target((x),y)",
        "#define run(x,y,...) target(x,y)",
        "#define run(x) target(x)",
        "#define run(target,y) target(target,y)",
        "#define target(x,y) run(x,y)\n#define run(x,y) target(x,y)",
    ],
)
def test_non_forwarding_and_ambiguous_macros_keep_their_spelling(
    tmp_path: Path, definition: str
) -> None:
    path = tmp_path / "sample.c"
    path.write_text(
        "int target(int x, int y) { return x + y; }\n"
        f"{definition}\n"
        "int check(void) { return run(1, 2); }\n"
    )
    graph = parse_file(str(path), "c")
    (call,) = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert graph.nodes[call.target_id].name == "sample:run"
    assert "macro_wrapper" not in dict(call.attributes)
