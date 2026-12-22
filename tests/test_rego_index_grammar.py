"""Reference indices must not poison unrelated rule call bindings."""

from pathlib import Path

import pytest

from trailmark.models.edges import EdgeKind
from trailmark.models.nodes import NodeOrigin
from trailmark.parse import parse_file
from trailmark.query.api import QueryEngine


@pytest.mark.mutation_fast
def test_dotted_value_heads_retain_their_full_names() -> None:
    source = Path(__file__).parent / "fixtures/audit/rego/ref_heads/policy.rego"
    graph = parse_file(str(source), "rego", strict=True)
    assert not graph.parse_diagnostics
    assert {
        n.id: n.location.start_line
        for n in graph.nodes.values()
        if n.origin == NodeOrigin.SYNTHETIC
    } == {"refheads:fruit.apple.seeds": 3, "refheads:fruit.orange.color": 4}


@pytest.mark.mutation_fast
def test_dotted_indexed_sets_and_adjacent_clauses_retain_owners(tmp_path: Path) -> None:
    source = tmp_path / "policy.rego"
    source.write_text(
        "package p\n"
        "found.vars[i][kind] contains value if { some i, value in input; kind := value.kind }\n"
        "found.vars[i].ref contains value if { some i, value in found.refs }\n"
        "found.refs[i] contains value if { some i, value in input }\n"
        "default result.response.ranges := []\n"
        "result.response.ranges := found.vars[key(input)].ref if enabled(input)\n"
        "if.legacy(x) := x\n"
        "key(x) := x.key\nenabled(x) := x.enabled\n"
    )
    graph = parse_file(str(source), "rego", strict=True)
    clauses = [n for n in graph.nodes.values() if n.name == "$clause"]
    assert [n.location.start_line for n in clauses] == list(range(2, 10))
    assert all(n.location.start_line == n.location.end_line for n in clauses)
    assert not {"p:found", "p:found.vars.ref", "p:contains", "p:if"} & graph.nodes.keys()
    assert "p:if.legacy" in graph.nodes
    assert {
        (e.source_id, e.kind, e.target_id)
        for e in graph.edges
        if e.kind in {EdgeKind.CALLS, EdgeKind.REFERENCES}
        and graph.nodes[e.source_id].name == "$clause"
    } == {
        ("p:found.vars.$clause@policy_3_0", EdgeKind.REFERENCES, "p:found.refs"),
        ("p:result.response.ranges.$clause@policy_6_0", EdgeKind.REFERENCES, "p:found.vars"),
        ("p:result.response.ranges.$clause@policy_6_0", EdgeKind.CALLS, "p:key"),
        ("p:result.response.ranges.$clause@policy_6_0", EdgeKind.CALLS, "p:enabled"),
    }


@pytest.mark.parametrize("broken", ["fruit..color", "fruit.", "fruit.items[key]."])
def test_incomplete_dotted_heads_keep_diagnostics(tmp_path: Path, broken: str) -> None:
    source = tmp_path / "policy.rego"
    source.write_text(f"package p\nfruit.count := 1\n{broken} := fruit.count\n")
    graph = parse_file(str(source), "rego")
    assert graph.parse_diagnostics
    assert not any(e.kind == EdgeKind.REFERENCES for e in graph.edges)
    with pytest.raises(ValueError, match="diagnostic"):
        parse_file(str(source), "rego", strict=True)


@pytest.mark.mutation_fast
def test_inline_condition_calls_the_local_rule() -> None:
    source = Path(__file__).parent / "fixtures/audit/rego/inline_if/policy.rego"
    graph = parse_file(str(source), "rego", strict=True)
    assert not graph.parse_diagnostics
    engine = QueryEngine.from_graph(graph)
    assert engine.paths_between("inlineif:allow", "inlineif:helper")
    calls = [
        e for e in graph.edges if e.target_id == "inlineif:helper" and e.kind == EdgeKind.CALLS
    ]
    assert len(calls) == 1 and calls[0].source_id == "inlineif:allow.$clause@policy_3_0"
    assert calls[0].location is not None and calls[0].location.start_col == 9


@pytest.mark.mutation_fast
def test_newlines_and_else_do_not_split_or_steal_calls(tmp_path: Path) -> None:
    source = tmp_path / "policy.rego"
    source.write_text(
        "package p\n"
        "choose(x) := x.items[0] if {\n"
        "  primary(x)\n"
        "} else := [] if\n"
        "  (fallback(x))\n"
        "other := {}\n"
        "primary(x) if { x }\n"
        "fallback(x) if { not x }\n"
        "last if\n"
        "  primary(input.x)\n"
    )
    graph = parse_file(str(source), "rego", strict=True)
    assert "p:if" not in graph.nodes and "p:other" in graph.nodes
    calls = [
        (e.source_id, e.target_id, e.location.start_line)
        for e in graph.edges
        if e.kind == EdgeKind.CALLS and e.location and graph.nodes[e.source_id].name == "$clause"
    ]
    assert calls == [
        ("p:choose.$clause@policy_2_0", "p:primary", 3),
        ("p:choose.$clause@policy_2_0", "p:fallback", 5),
        ("p:last.$clause@policy_9_0", "p:primary", 10),
    ]


@pytest.mark.mutation_fast
def test_adjacent_facts_and_legacy_if_names_are_independent(tmp_path: Path) -> None:
    source = tmp_path / "policy.rego"
    source.write_text(
        'package p\nmatch("ok")\nmatch("OK")\n'
        "a := 1\nif(x) := x\nb := 2\nif[k] := k\n"
        "flags contains 1\nflags contains 2\n"
    )
    graph = parse_file(str(source), "rego", strict=True)
    clauses = [n for n in graph.nodes.values() if n.name == "$clause"]
    assert [n.location.start_line for n in clauses] == list(range(2, 10))
    assert all(n.location.end_line == n.location.start_line for n in clauses)
    assert {"p:a", "p:b", "p:if", "p:match", "p:flags"} <= graph.nodes.keys()
    assert not any(
        e.kind == EdgeKind.CALLS and graph.nodes[e.source_id].name == "$clause" for e in graph.edges
    )


@pytest.mark.mutation_fast
def test_parentheses_and_terminal_else_keep_their_rule_boundaries(tmp_path: Path) -> None:
    source = tmp_path / "policy.rego"
    source.write_text(
        "package p\n"
        "first(x) := x if (check(x)) else := false\n"
        "other := true if { check(1) } { check(2) } { check(3) }\n"
        "final := true if { check(4) }\n"
        "else := false\n"
        "next := check(5)\n"
        "if(x) { check(x) }\n"
        "check(x) { x }\n"
    )
    graph = parse_file(str(source), "rego", strict=True)
    assert [
        e.source_id for e in graph.edges if e.kind == EdgeKind.CALLS and e.target_id == "p:check"
    ] == [
        "p:first.$clause@policy_2_0",
        *(["p:other.$clause@policy_3_0"] * 3),
        "p:final.$clause@policy_4_0",
        "p:next.$clause@policy_6_0",
        "p:if.$clause@policy_7_0",
    ]


def test_indexed_set_values_and_comprehensions_preserve_calls(tmp_path: Path) -> None:
    source = tmp_path / "policy.rego"
    source.write_text(
        "package p\nkey(x) := x\n"
        "group[i][j] contains entry if {\n"
        "  arr := [0, i + 1]\n"
        "  entry := {\n"
        '    "name": key(arr[i + 1],),\n'
        '    "index": {1} | {x | some x in input},\n'
        "  }\n"
        "}\n"
        "lookup := {k: key(v) | some k, v in input}\n"
    )
    graph = parse_file(str(source), "rego", strict=True)
    calls = [
        (e.source_id, e.location.start_line)
        for e in graph.edges
        if e.kind == EdgeKind.CALLS and e.target_id == "p:key" and e.location
    ]
    assert calls == [("p:group.$clause@policy_3_0", 6), ("p:lookup.$clause@policy_10_0", 10)]


@pytest.mark.parametrize(
    "index", ["input.request.object.spec.type", "input.items[input.key]", "key(input.kind)"]
)
def test_reference_indices_preserve_rule_bodies_and_local_calls(tmp_path: Path, index: str) -> None:
    source = tmp_path / "policy.rego"
    source.write_text(
        "package p\nkey(x) = x\nhelper(x) = x\nallow {\n"
        ' types := {"NodePort", "ExternalName"}\n'
        f" types[{index}]\n helper(true)\n}}\n"
    )
    graph = parse_file(str(source), "rego", strict=True)
    assert not graph.parse_diagnostics
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS and e.target_id == "p:helper"]
    assert len(calls) == 1
    assert calls[0].location and calls[0].location.start_line == 7
    assert graph.nodes[calls[0].source_id].name == "$clause"


def test_index_text_in_literals_and_comments_does_not_create_declarations(tmp_path: Path) -> None:
    source = tmp_path / "policy.rego"
    source.write_text(
        'package p\nallow {\n text := "types[input.fake()]"\n'
        ' # types[input.comment()]\n types := {"x"}\n types[input.key]\n}\n'
    )
    graph = parse_file(str(source), "rego", strict=True)
    assert not graph.parse_diagnostics
    assert {n.name for n in graph.nodes.values()} == {"p", "allow", "$clause"}


@pytest.mark.mutation_fast
def test_malformed_index_still_reports_recovery_and_blocks_guesses(tmp_path: Path) -> None:
    source = tmp_path / "policy.rego"
    source.write_text("package p\nhelper(x) = x\nallow {\n types[input.key\n helper(true)\n}\n")
    graph = parse_file(str(source), "rego")
    assert graph.parse_diagnostics
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS and e.source_id != "p:allow"]
    assert not any(e.target_id == "p:helper" for e in calls)
    assert any(graph.nodes[e.target_id].origin == NodeOrigin.PROXY for e in calls)
