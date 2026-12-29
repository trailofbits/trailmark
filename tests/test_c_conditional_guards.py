"""Preprocessor guards describe when source occurrences are selected."""

import json
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from tree_sitter import Parser
from tree_sitter_language_pack import get_language

from trailmark.models import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.parse import parse_directory, parse_file
from trailmark.parsers._c_conditional_guards import collect_guarded_evidence
from trailmark.query.api import QueryEngine
from trailmark.storage.graph_store import GraphStore

_LANGUAGES = (("c", "c"), ("cpp", "cpp"), ("objc", "m"))
_CHOOSE = """int left(void) { return 1; }
int right(void) { return 2; }
int choose(void) {
#ifdef LEFT
    return left();
#else
    return right();
#endif
}
"""


def _guard(expression: str, value: bool) -> dict[str, object]:
    return {"expression": expression, "value": value}


def _guards(edge: CodeEdge) -> list[dict[str, object]]:
    return json.loads(str(dict(edge.attributes)["conditional_guards"]))


@pytest.mark.mutation_fast
@pytest.mark.parametrize(("language", "extension"), _LANGUAGES)
def test_guard_inversion_changes_call_evidence_without_changing_binding(
    tmp_path: Path, language: str, extension: str
) -> None:
    path = tmp_path / f"app.{extension}"
    path.write_text(_CHOOSE)
    graph = parse_file(str(path), language, strict=True)
    assert not graph.parse_diagnostics
    store = GraphStore(graph)
    engine = QueryEngine(store)
    sites = engine.call_sites("choose")
    assert len(sites) == 2
    for site, name, line, enabled in zip(
        sites, ("left", "right"), (5, 7), (True, False), strict=True
    ):
        guards = [_guard("defined(LEFT)", enabled)]
        (edge,) = store.call_site_edges(site["id"])
        assert edge.location and (edge.location.start_line, edge.location.start_col) == (line, 11)
        assert (edge.source_id, edge.target_id) == ("app:choose", f"app:{name}")
        assert edge.confidence == EdgeConfidence.CERTAIN
        assert _guards(edge) == guards
        assert site["syntax"] == name + "()"
        assert not site["gaps"]
        assert site["bindings"] == [
            {"target_id": edge.target_id, "confidence": "certain", "conditional_guards": guards}
        ]
        (row,) = engine.caller_inventory(name)["incoming"]
        assert row["call_site_id"] == site["id"]
        assert dict(row["edge"]["attributes"]) == dict(edge.attributes)
    restored = QueryEngine.from_snapshot(engine.to_snapshot())
    assert restored.call_sites("choose") == sites

    # Splicing directive keywords shifts call locations but preserves the tests.
    path.write_text(_CHOOSE.replace("#ifdef", "#i\\\nfdef").replace("#else", "#el\\\nse"))
    spliced = QueryEngine.from_graph(parse_file(str(path), language, strict=True))
    assert [s["bindings"] for s in spliced.call_sites("choose")] == [s["bindings"] for s in sites]
    assert spliced.diff_against(restored)["call_sites"] == {"added": [], "removed": []}

    path.write_text(_CHOOSE.replace("#ifdef", "#ifndef"))
    after = QueryEngine.from_graph(parse_file(str(path), language, strict=True))
    changed = after.diff_against(restored)
    assert changed["edges"] == {"added": [], "removed": []}
    for side, left in (("removed", True), ("added", False)):
        changes = changed["call_sites"][side]
        assert len(changes) == 2
        assert {
            item["syntax"]: json.loads(
                dict(item["bindings"][0]["attributes"])["conditional_guards"]
            )
            for item in changes
        } == {
            "left()": [_guard("defined(LEFT)", left)],
            "right()": [_guard("defined(LEFT)", not left)],
        }


@pytest.mark.mutation_fast
@pytest.mark.parametrize(("language", "extension"), _LANGUAGES)
def test_nested_arms_keep_preceding_tests_and_restore_the_outer_context(
    tmp_path: Path, language: str, extension: str
) -> None:
    path = tmp_path / f"app.{extension}"
    path.write_text(
        """void tick(void) {}
void run(void) {
    tick();
#ifndef OMIT
# ifdef FIRST
    tick();
# elif MODE /* test */ == 2
    tick();
# elif !defined(LAST)
    tick();
# else
    tick();
# endif
    tick();
#else
    tick();
#endif
    tick();
}
"""
    )
    engine = QueryEngine.from_directory(str(tmp_path), language, strict=True)
    sites = engine.call_sites("run")
    outer = [_guard("defined(OMIT)", False)]
    previous = [*outer, _guard("defined(FIRST)", False)]
    after_second = [*previous, _guard("MODE == 2", False)]
    assert len(sites) == 8
    assert {site["syntax"] for site in sites} == {"tick()"}
    assert {
        site["location"]["start_line"]: site["bindings"][0].get("conditional_guards")
        for site in sites
    } == {
        3: None,
        6: [*outer, _guard("defined(FIRST)", True)],
        8: [*previous, _guard("MODE == 2", True)],
        10: [*after_second, _guard("defined(LAST)", False)],
        12: [*after_second, _guard("defined(LAST)", True)],
        14: outer,
        16: [_guard("defined(OMIT)", True)],
        18: None,
    }


@pytest.mark.mutation_fast
@pytest.mark.parametrize(("language", "extension"), _LANGUAGES)
def test_repeated_cross_file_call_keeps_each_guard_through_linking_and_diff(
    tmp_path: Path, language: str, extension: str
) -> None:
    path = tmp_path / f"app.{extension}"
    (tmp_path / f"lib.{extension}").write_text("void tick(void) {}\n")
    source = """void tick(void);
#if ENABLED
void run(void) {
/* #endif */
#if LOCAL
    tick();
#elifdef REPLAY
    tick();
#elifndef QUIET
    tick();
#endif
}
#endif
"""
    path.write_text(source)
    graph = parse_directory(str(tmp_path), language, strict=True)
    engine = QueryEngine.from_graph(graph)
    sites = engine.call_sites("run")
    assert len(sites) == 3
    outer = _guard("ENABLED", True)
    for site, guards in zip(
        sites,
        (
            [outer, _guard("LOCAL", True)],
            [outer, _guard("LOCAL", False), _guard("defined(REPLAY)", True)],
            [
                outer,
                _guard("LOCAL", False),
                _guard("defined(REPLAY)", False),
                _guard("defined(QUIET)", False),
            ],
        ),
        strict=True,
    ):
        assert site["syntax"] == "tick()"
        assert site["bindings"] == [
            {
                "target_id": rf"lib\.{extension}:tick",
                "confidence": "inferred",
                "conditional_guards": guards,
            }
        ]
    path.write_text(source.replace("REPLAY", "PLAYBACK"))
    after = QueryEngine.from_directory(str(tmp_path), language, strict=True)
    diff = after.diff_against(engine)
    for side in ("removed", "added"):
        assert sorted(row["occurrence"] for row in diff["call_sites"][side]) == [2, 3]


@pytest.mark.mutation_fast
@pytest.mark.parametrize("language", ["c", "cpp"])
def test_guards_preserve_callback_and_function_value_evidence(
    tmp_path: Path, language: str
) -> None:
    path = tmp_path / f"app.{language}"
    path.write_text(
        """int tick(void) { return 0; }
#ifdef ENABLED
void fire(int (*cb)(void)) { cb(); }
void run(void) { fire(tick); }
#endif
"""
    )
    graph = parse_file(str(path), language, strict=True)
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    (reference,) = [e for e in graph.edges if e.kind == EdgeKind.REFERENCES]
    assert [e.confidence for e in calls] == [EdgeConfidence.UNCERTAIN, EdgeConfidence.CERTAIN]
    assert dict(calls[0].attributes)["binding_blocked"] is True
    assert (reference.source_id, reference.target_id) == ("app:run", "app:tick")
    assert reference.confidence == EdgeConfidence.INFERRED
    assert dict(reference.attributes)["reference_context"] == "callback_argument"
    assert all(_guards(e) == [_guard("defined(ENABLED)", True)] for e in [*calls, reference])


@pytest.mark.mutation_fast
@pytest.mark.parametrize(("language", "extension"), _LANGUAGES)
def test_directive_expressions_do_not_add_runtime_calls_or_status_uses(
    tmp_path: Path, language: str, extension: str
) -> None:
    path = tmp_path / f"app.{extension}"
    path.write_text(
        """int DEBUG(int x) { return x; }
int debug(int x) { return x; }
#define DEBUG(v) ((v) > 0)
#define PICK(v) 1
#define abort() 0
int use(void) {
#if DEBUG(1) && \\
    PICK(debug)
    return debug(3);
#elif abort()
    return debug(4);
#endif
#undef DEBUG
    return DEBUG(5);
}
"""
    )
    graph = parse_file(str(path), language, strict=True)
    engine = QueryEngine.from_graph(graph)
    sites = engine.call_sites("use")
    assert [s["syntax"] for s in sites] == ["debug(3)", "debug(4)", "DEBUG(5)"]
    assert sites[2]["bindings"] == [{"target_id": "app:DEBUG", "confidence": "certain"}]
    expr = "DEBUG(1) && PICK(debug)"
    assert [s["bindings"][0].get("conditional_guards") for s in sites] == [
        [_guard(expr, True)],
        [_guard(expr, False), _guard("abort()", True)],
        None,
    ]
    assert not [e for e in graph.edges if e.kind == EdgeKind.REFERENCES]
    assert not graph.nodes["app:use"].exception_events
    assert [(u.call.start_line, u.action) for u in graph.error_evidence["app:use"].uses] == [
        (9, "forward"),
        (11, "forward"),
        (14, "forward"),
    ]


@pytest.mark.mutation_fast
def test_file_guard_only_qualifies_located_executable_edges(tmp_path: Path) -> None:
    path = tmp_path / "app.c"
    source = b"#if ENABLED\nvoid tick(void) {}\nvoid run(void) { tick(); }\n#endif\n"
    path.write_bytes(source)
    graph = parse_file(str(path), "c", strict=True)
    (call,) = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert _guards(call) == [_guard("ENABLED", True)]

    # Reuse the physical occurrence for another relationship and include a
    # reference with no source span. Neither establishes a guarded call site.
    other = replace(call, kind=EdgeKind.TYPE_USES, attributes=())
    unlocated = replace(call, kind=EdgeKind.REFERENCES, location=None, attributes=())
    graph.edges[:] = [other, unlocated, replace(call, attributes=())]
    graph.call_sites.clear()
    root = Parser(get_language("c")).parse(source).root_node
    collect_guarded_evidence(root, str(path), graph, source=source)
    assert graph.edges == [other, unlocated, call]


@pytest.mark.mutation_fast
def test_unknown_guard_attributes_leave_legacy_call_bindings_readable(tmp_path: Path) -> None:
    path = tmp_path / "app.c"
    path.write_text("void tick(void) {}\nvoid run(void) { tick(); }\n")
    graph = parse_file(str(path), "c", strict=True)
    (edge,) = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    index = graph.edges.index(edge)
    expected = QueryEngine.from_graph(graph).call_sites("run")
    assert expected[0]["bindings"] == [{"target_id": "app:tick", "confidence": "certain"}]
    for raw in (
        True,
        "invalid",
        "[" * 10_000,
        "null",
        "{}",
        "[]",
        "[true]",
        "[{}]",
        '[{"expression": 1, "value": true}]',
        '[{"expression": " ", "value": true}]',
        '[{"expression": "X", "value": 1}]',
        '[{"expression": "X", "value": true, "extra": true}]',
        '[{"expression": "X", "value": false}, {}]',
    ):
        graph.edges[index] = replace(edge, attributes=(("conditional_guards", raw),))
        assert QueryEngine.from_graph(graph).call_sites("run") == expected


@pytest.mark.mutation_fast
@pytest.mark.parametrize(("language", "extension"), _LANGUAGES)
def test_split_braces_preserve_existing_recovery_profiles(
    tmp_path: Path, language: str, extension: str
) -> None:
    path = tmp_path / f"app.{extension}"
    path.write_text(
        """int left(void) { return 1; }
int right(void) { return 2; }
int choose(int x) {
#ifdef LEFT
    if (x) { left();
#else
    if (!x) { right();
#endif
        x++;
    }
    return x;
}
"""
    )
    graph = parse_file(str(path), language)
    assert {d.kind for d in graph.parse_diagnostics} == {"syntax_error", "syntax_recovery"}
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert len(calls) == 2
    assert all(e.confidence == EdgeConfidence.UNCERTAIN for e in calls)
    assert all("conditional_guards" not in dict(e.attributes) for e in calls)
    assert {
        e.target_id: json.loads(str(dict(e.attributes)["conditional_profiles"])) for e in calls
    } == {"app:left": ["defined(LEFT)=true"], "app:right": ["defined(LEFT)=false"]}


@pytest.mark.parametrize(("language", "extension"), _LANGUAGES)
@pytest.mark.parametrize(("option", "selected"), [("-DLEFT", "left"), ("-ULEFT", "right")])
def test_compiler_selected_translation_has_only_the_active_occurrence(
    tmp_path: Path, language: str, extension: str, option: str, selected: str
) -> None:
    clang = shutil.which("clang")
    if clang is None:
        pytest.skip("Clang unavailable")
    path = tmp_path / f"raw.{extension}"
    path.write_text(_CHOOSE)
    compiled = tmp_path / f"compiled.{extension}"
    subprocess.run(  # noqa: S603
        [clang, "-E", "-P", option, str(path), "-o", str(compiled)], check=True, capture_output=True
    )
    engine = QueryEngine.from_graph(parse_file(str(compiled), language, strict=True))
    (site,) = engine.call_sites("choose")
    assert site["syntax"] == selected + "()"
    assert site["bindings"] == [{"target_id": f"compiled:{selected}", "confidence": "certain"}]
