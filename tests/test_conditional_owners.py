"""Keep competing C-family declarations and references in their physical source arms."""

import json
from pathlib import Path

import pytest

from trailmark.models import CodeEdge, CodeGraph, EdgeConfidence, EdgeKind, NodeKind
from trailmark.parse import parse_directory
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _parse(path: Path, language: str, source: str) -> CodeGraph:
    path.write_text(source)
    graph = parse_directory(str(path.parent), language, strict=True)
    assert graph.source_file_counts == {language: 1}
    assert not graph.parse_diagnostics
    return graph


def _guards(edge: CodeEdge) -> list[tuple[str, bool]]:
    raw = dict(edge.attributes)["conditional_guards"]
    assert isinstance(raw, str)
    return [(item["expression"], item["value"]) for item in json.loads(raw)]


def test_objc_duplicate_repair_keeps_c_and_selector_lookup_separate(tmp_path: Path) -> None:
    source = """void go(void) {}
@interface A
- (void)go;
- (void)run;
@end
@implementation A
- (void)go {}
- (void)run { go(); [self go]; }
@end
"""
    duplicate = """#if LEFT
void unrelated(void) {}
#else
void unrelated(void) {}
#endif
"""
    for suffix in ("", duplicate):
        graph = _parse(tmp_path / "app.m", "objc", source + suffix)
        call, message = QueryEngine.from_graph(graph).call_sites(r"app\.m:A.run")
        for site, syntax, column, target, confidence in (
            (call, "go()", 14, r"app\.m:go", "certain"),
            (message, "[self go]", 20, r"app\.m:A.go", "inferred"),
        ):
            assert site["syntax"] == syntax
            assert (site["location"]["start_line"], site["location"]["start_col"]) == (8, column)
            assert site["bindings"] == [{"target_id": target, "confidence": confidence}]


@pytest.mark.parametrize("directive", ["elifdef SECOND", "elif defined(SECOND)"])
def test_objc_elif_preserves_all_alternatives(tmp_path: Path, directive: str) -> None:
    graph = _parse(
        tmp_path / "app.m",
        "objc",
        f"""#if FIRST
struct X {{ int x; }};
#{directive}
struct X {{ double x; }};
#else
struct X {{ char x; }};
#endif
""",
    )
    assert {u.location.start_line for u in graph.nodes.values() if u.name == "X"} == {2, 4, 6}
    for line, expected in [
        (2, [("FIRST", True)]),
        (4, [("FIRST", False), ("defined(SECOND)", True)]),
        (6, [("FIRST", False), ("defined(SECOND)", False)]),
    ]:
        target = rf"app\.m:X@{line}_0"
        assert graph.nodes[target].location.start_line == line
        (edge,) = [e for e in graph.edges if e.target_id == target]
        assert (edge.source_id, edge.kind) == (r"app\.m", EdgeKind.CONTAINS)
        assert _guards(edge) == expected


@pytest.mark.parametrize("directive", ["elifdef SECOND", "elif defined(SECOND)"])
def test_objc_inherits_from_ancestors_but_never_sibling_arms(
    tmp_path: Path, directive: str
) -> None:
    (tmp_path / "alternate.h").write_text("@interface Base\n@end\n@protocol P\n@end\n")
    folder = tmp_path / "src"
    folder.mkdir()
    graph = _parse(
        folder / "app.m",
        "objc",
        f"""#if FIRST
@interface Base
@end
@protocol P
@end
#if INNER
@interface Local : Base <P>
@end
#endif
#{directive}
#include "../alternate.h"
@interface Other : Base <P>
@end
#endif
""",
    )
    assert r"app\.m:Other" in graph.nodes
    edges = [e for e in graph.edges if e.kind in {EdgeKind.INHERITS, EdgeKind.IMPLEMENTS}]
    assert [(e.source_id, e.kind, e.target_id) for e in edges] == [
        (r"app\.m:Local", EdgeKind.INHERITS, r"app\.m:Base"),
        (r"app\.m:Local", EdgeKind.IMPLEMENTS, r"app\.m:@protocol(P)"),
    ]
    for edge in edges:
        assert edge.location and edge.location.start_line == 7
        assert edge.confidence == EdgeConfidence.INFERRED
        assert dict(edge.attributes)["exact_target"] is True
        assert _guards(edge) == [("FIRST", True), ("INNER", True)]


@pytest.mark.parametrize("early", [True, False])
def test_objc_category_adopts_protocol_only_for_visible_class(tmp_path: Path, early: bool) -> None:
    interface = "@interface Service\n@end\n"
    source = "@protocol P\n@end\n" + (interface if early else "")
    source += """#if FEATURE
@interface Service (Extras) <P>
- (void)other;
@end
#endif
"""
    graph = _parse(tmp_path / "app.m", "objc", source + ("" if early else interface))
    assert r"app\.m:Service.other" in graph.nodes
    edges = [e for e in graph.edges if e.kind == EdgeKind.IMPLEMENTS]
    if not early:
        assert edges == []
        return
    (edge,) = edges
    assert (edge.source_id, edge.target_id) == (r"app\.m:Service", r"app\.m:@protocol(P)")
    assert edge.location and edge.location.start_line == 6
    assert edge.confidence == EdgeConfidence.INFERRED
    assert _guards(edge) == [("FEATURE", True)]
    assert "conditional_guards" not in dict(graph.nodes[edge.source_id].attributes)


@pytest.mark.parametrize(
    ("owner", "qualifier", "other"),
    [
        ("protocol", "", "run"),
        ("interface", "", "run"),
        ("protocol", "@optional\n", "other"),
        ("protocol", "@required\n", "run"),
    ],
)
def test_objc_guarded_signatures(tmp_path: Path, owner: str, qualifier: str, other: str) -> None:
    graph = _parse(
        tmp_path / "app.m",
        "objc",
        f"""@{owner} Service
{qualifier}#if LEFT
- (int)run;
#else
- (float){other};
#endif
@end
""",
    )
    methods = sorted(
        (u for u in graph.nodes.values() if u.kind == NodeKind.METHOD),
        key=lambda u: u.location.start_line,
    )
    assert len(methods) == 2
    expected_owner = r"app\.m:@protocol(Service)" if owner == "protocol" else r"app\.m:Service"
    for method, name, result, first in zip(
        methods, ["run", other], ["int", "float"], [True, False], strict=True
    ):
        assert method.name == name and method.return_type and method.return_type.name == result
        assert bool(dict(method.attributes).get("objc_optional")) == (qualifier == "@optional\n")
        (edge,) = [
            e for e in graph.edges if e.kind == EdgeKind.CONTAINS and e.target_id == method.id
        ]
        assert edge.source_id == expected_owner
        assert _guards(edge) == [("LEFT", first)]
        assert method.location.start_line == (3 if first else 5) + bool(qualifier)


@pytest.mark.parametrize("scope", ["struct", "namespace", "reopened"])
def test_cpp_nested_conditional_types_own_only_their_members(tmp_path: Path, scope: str) -> None:
    source = """#if LEFT
struct S { int first() { return 1; } };
#else
struct S { double second() { return 2; } };
#endif
"""
    if scope == "reopened":
        source = "".join(
            f"namespace X {{ {line} }}\n" if line.startswith("struct") else line + "\n"
            for line in source.splitlines()
        )
    else:
        source = f"{scope} X {{\n" + source + "};\n"
    graph = _parse(tmp_path / "app.cpp", "cpp", source)
    types = sorted(
        (u for u in graph.nodes.values() if u.name == "S"), key=lambda u: u.location.start_line
    )
    assert len(types) == 2
    for unit, name, first in zip(types, ["first", "second"], [True, False], strict=True):
        (owner,) = [e for e in graph.edges if e.target_id == unit.id]
        assert (owner.source_id, owner.kind) == (r"app\.cpp:X", EdgeKind.CONTAINS)
        (member,) = [e for e in graph.edges if e.source_id == unit.id]
        assert member.kind == EdgeKind.CONTAINS and member.target_id == f"{unit.id}.{name}"
        assert graph.nodes[member.target_id].location.start_line == unit.location.start_line
        assert _guards(owner) == _guards(member) == [("LEFT", first)]


@pytest.mark.parametrize(("language", "extension"), [("c", "c"), ("cpp", "cpp")])
def test_competing_types_bind_in_their_own_arm(
    tmp_path: Path, language: str, extension: str
) -> None:
    use = "void handle(struct Data item) {}" if language == "c" else "struct Child : Data {};"
    graph = _parse(
        tmp_path / f"app.{extension}",
        language,
        f"""#if LEFT
struct Data {{ int i; }};
{use}
#else
struct Data {{ double d; }};
{use}
#endif
""",
    )
    engine = QueryEngine.from_graph(graph)
    restored = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    kind = EdgeKind.TYPE_USES if language == "c" else EdgeKind.INHERITS
    confidence = EdgeConfidence.CERTAIN if language == "c" else EdgeConfidence.INFERRED
    edges = [e for e in graph.edges if e.kind == kind]
    assert len(edges) == 2
    for edge in edges:
        line = graph.nodes[edge.source_id].location.start_line
        assert line in (3, 6)
        assert edge.target_id == rf"app\.{extension}:Data@{line - 1}_0"
        assert graph.nodes[edge.target_id].location.start_line == line - 1
        assert edge.confidence == confidence
        assert _guards(edge) == [("LEFT", line == 3)]
    records = json.loads(restored.to_json())
    assert {e["target"] for e in records["edges"] if e["kind"] == kind.value} == {
        rf"app\.{extension}:Data@2_0",
        rf"app\.{extension}:Data@5_0",
    }


@pytest.mark.parametrize(("language", "extension"), [("c", "c"), ("cpp", "cpp")])
def test_conditional_signature_types_keep_lexical_targets(
    tmp_path: Path, language: str, extension: str
) -> None:
    cpp = language == "cpp"
    declaration = "struct Data {};" if cpp else "typedef struct Data { int x; } Data;"
    prefix = "struct Data {};\nnamespace N {\n" if cpp else ""
    suffix = "}\n" if cpp else ""
    graph = _parse(
        tmp_path / f"app.{extension}",
        language,
        prefix
        + f"""#if LEFT
{declaration}
#if INNER
void handle(Data item) {{}}
#endif
#else
{declaration}
void handle(Data item) {{}}
#endif
"""
        + suffix,
    )
    uses = [e for e in graph.edges if e.kind == EdgeKind.TYPE_USES]
    assert len(uses) == 2
    offset = 2 if cpp else 0
    lines = set()
    for edge in uses:
        source, target = graph.nodes[edge.source_id], graph.nodes[edge.target_id]
        line = source.location.start_line - offset
        assert source.name == "handle" and target.name == "Data"
        assert edge.confidence == EdgeConfidence.CERTAIN
        assert _guards(edge) == (
            [("LEFT", True), ("INNER", True)] if line == 4 else [("LEFT", False)]
        )
        lines.add((line, target.location.start_line - offset))
    assert lines == {(4, 2), (8, 7)}
    engine = QueryEngine.from_graph(graph)
    assert "conditional_type_targets" not in engine.to_json()
    restored = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    records = json.loads(restored.to_json())
    assert len([e for e in records["edges"] if e["kind"] == "type_uses"]) == 2


def test_objc_categories_extend_the_variant_visible_in_each_arm(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path / "app.m",
        "objc",
        """@protocol P
@end
#if LEFT
@interface Service
@end
@interface Service (Extras) <P>
- (void)go;
@end
#else
@interface Service
@end
@interface Service (Other) <P>
- (void)next;
@end
#endif
""",
    )
    assert r"app\.m:Service" not in graph.nodes
    for line, name in [(4, "go"), (10, "next")]:
        owner = rf"app\.m:Service@{line}_0"
        edges = [e for e in graph.edges if e.source_id == owner]
        assert {(e.kind, e.target_id) for e in edges} == {
            (EdgeKind.CONTAINS, f"{owner}.{name}"),
            (EdgeKind.IMPLEMENTS, r"app\.m:@protocol(P)"),
        }
        assert all(_guards(e) == [("LEFT", line == 4)] for e in edges)


def test_objc_conditional_signatures_do_not_hide_a_unique_body(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path / "app.m",
        "objc",
        """@interface Service
#if LEFT
- (int)go:(int)left;
#else
- (int)go:(int)right;
#endif
@end
@implementation Service
- (void)work { [self go:1]; }
- (int)go:(int)value { return value; }
@end
""",
    )
    assert {u.location.start_line for u in graph.nodes.values() if u.name == "go:"} == {3, 5, 10}
    (site,) = QueryEngine.from_graph(graph).call_sites(r"app\.m:Service.work")
    assert (site["location"]["start_line"], site["location"]["start_col"]) == (9, 15)
    assert site["bindings"] == [{"target_id": r"app\.m:Service.go:", "confidence": "inferred"}]


def test_cpp_unrelated_scopes_keep_their_own_unpositioned_types(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path / "app.cpp",
        "cpp",
        """#if LEFT
namespace A { struct Data {}; }
struct X { struct Nested {}; };
#else
namespace B { struct Data {}; }
struct Y { struct Nested {}; };
#endif
""",
    )
    assert {
        (e.source_id, e.target_id)
        for e in graph.edges
        if e.kind == EdgeKind.CONTAINS and graph.nodes[e.target_id].name in {"Data", "Nested"}
    } == {
        (rf"app\.cpp:{owner}", rf"app\.cpp:{owner}.{member}")
        for owner, member in [("A", "Data"), ("B", "Data"), ("X", "Nested"), ("Y", "Nested")]
    }


def test_objc_matching_text_in_two_groups_does_not_establish_visibility(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path / "app.m",
        "objc",
        """#if ACTIVE
@interface Base
@end
@protocol P
@end
#endif
#if ACTIVE
@interface Child : Base <P>
@end
#endif
""",
    )
    assert {unit.name for unit in graph.nodes.values()} >= {"Base", "Child", "P"}
    assert not any(e.kind in {EdgeKind.INHERITS, EdgeKind.IMPLEMENTS} for e in graph.edges)
