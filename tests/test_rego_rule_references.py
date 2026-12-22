"""Policy rule dependencies remain distinct from runtime call relationships."""

from pathlib import Path

import pytest

from tests.parse_work import parse_work
from trailmark.models.edges import EdgeKind
from trailmark.models.nodes import NodeKind
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine


# Run this bounded parse before other binders in case the scope walk never stops.
@pytest.mark.mutation_fast
def test_rule_parameters_some_and_assignments_shadow_rule_names(tmp_path: Path) -> None:
    source = tmp_path / "shadow.rego"
    source.write_text(
        "package shadow\n"
        "invalid = true\n"
        "parameter(invalid) { invalid == true }\n"
        "local { invalid := true; invalid }\n"
        "quantified { some invalid; invalid == 1 }\n"
    )

    graph, _ = parse_work(source, language="rego", max_work=100_000)

    assert not [edge for edge in graph.edges if edge.kind == EdgeKind.REFERENCES]


@pytest.mark.mutation_fast
def test_dotted_rules_merge_clauses_without_merging_siblings(tmp_path: Path) -> None:
    (tmp_path / "first.rego").write_text(
        'package lib\ndocs.render("title") := "Title"\ndocs.count := 1\n'
    )
    (tmp_path / "second.rego").write_text(
        'package lib\ndocs["render"]("body") := "Body"\n'
        "local := docs.render(input) if docs.count > 0\n"
    )
    (tmp_path / "app.rego").write_text(
        "package app\nimport data.lib as shared\n"
        "other := shared.docs.render(input) if shared.docs.count > 0\n"
    )
    graph = parse_directory(str(tmp_path), "rego", strict=True)
    assert {
        e.target_id
        for e in graph.edges
        if e.source_id == "lib:docs.render" and e.kind == EdgeKind.CALLS
    } == {
        "lib:docs.render.$clause@first_2_0",
        "lib:docs.render.$clause@second_2_0",
    }
    engine = QueryEngine.from_graph(graph)
    for clause in ("lib:local.$clause@second_3_0", "app:other.$clause@app_3_0"):
        assert {(e.kind, e.target_id) for e in graph.edges if e.source_id == clause} == {
            (EdgeKind.CALLS, "lib:docs.render"),
            (EdgeKind.REFERENCES, "lib:docs.count"),
        }
        assert engine.call_sites(clause)[0]["bindings"] == [
            {"target_id": "lib:docs.render", "confidence": "inferred"}
        ]


@pytest.mark.parametrize(
    "conflict",
    [
        "package lib.docs\nrender(x) := x\ncount := 2",
        "package lib\ndocs.render(x, y) := x\ndocs.count(x) := x",
        "package lib\ndocs.render(x) := x\ndocs.count := 2\ninvalid..head := 1",
    ],
)
@pytest.mark.parametrize("reverse", [False, True])
def test_dotted_rules_require_consistent_packages_and_clauses(
    tmp_path: Path, conflict: str, reverse: bool
) -> None:
    files = ["package lib\ndocs.render(x) := x\ndocs.count := 1", conflict]
    if reverse:
        files.reverse()
    for i, source in enumerate(files):
        (tmp_path / f"lib{i}.rego").write_text(source + "\n")
    (tmp_path / "app.rego").write_text(
        "package app\nimport data.lib\nentry := lib.docs.render(input) if lib.docs.count > 0\n"
    )
    graph = parse_directory(str(tmp_path), "rego")
    (use,) = [e for e in graph.edges if e.source_id == "app:entry.$clause@app_3_0"]
    assert use.kind == EdgeKind.CALLS and graph.nodes[use.target_id].kind == NodeKind.PROXY


@pytest.mark.mutation_fast
def test_dotted_rules_reject_shadowed_dynamic_or_unimported_paths(tmp_path: Path) -> None:
    (tmp_path / "lib.rego").write_text("package lib\ndocs.render(x) := x\ndocs.count := 1\n")
    (tmp_path / "module.rego").write_text("package docs.render\nvalue := true\n")
    (tmp_path / "nested.rego").write_text("package app.docs\nrender(x) := x\ncount := 1\n")
    (tmp_path / "app.rego").write_text(
        "package app\nimport data.lib as shared\n"
        "hidden(shared) := shared.docs.render(input) if shared.docs.count > 0\n"
        "missing := docs.render(input) if docs.count > 0\n"
        "dynamic := shared[input.key].count\n"
        "wrong := shared.docs.render(input, input)\n"
    )
    (tmp_path / "collision.rego").write_text(
        "package app\nimport data.lib\nlib.docs.alt := true\n"
        "colliding := lib.docs.render(input) if lib.docs.count > 0\n"
    )
    graph = parse_directory(str(tmp_path), "rego", strict=True)
    assert not any(e.kind == EdgeKind.REFERENCES for e in graph.edges)
    calls = [
        e
        for e in graph.edges
        if e.kind == EdgeKind.CALLS and not dict(e.attributes).get("rego_clause")
    ]
    assert len(calls) == 4
    assert all(graph.nodes[e.target_id].kind == NodeKind.PROXY for e in calls)


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    ("imports", "function", "value"),
    [
        ("", "data.lib.build", "data.lib.labels"),
        ("import data.lib", "lib.build", "lib.labels"),
        ("import data.lib as shared", "shared.build", "shared.labels"),
        ("import data.lib.build as make\nimport data.lib.labels", "make", "labels"),
    ],
)
def test_selected_data_imports_separate_calls_and_policy_references(
    tmp_path: Path, imports: str, function: str, value: str
) -> None:
    (tmp_path / "lib.rego").write_text("package lib\nbuild(x) := x\nlabels := [true]\n")
    (tmp_path / "app.rego").write_text(
        f"package app\n{imports}\nentry {{ {function}(input.x); {value}[0] }}\n"
    )
    graph = parse_directory(str(tmp_path), language="rego", strict=True)
    uses = [e for e in graph.edges if e.kind == EdgeKind.IMPORTS]
    assert len(uses) == imports.count("import")
    assert all(e.location is not None and e.target_id in graph.nodes for e in uses)
    relationships = {
        (e.kind, e.target_id) for e in graph.edges if e.source_id.startswith("app:entry.$clause")
    }
    assert relationships == {(EdgeKind.CALLS, "lib:build"), (EdgeKind.REFERENCES, "lib:labels")}


@pytest.mark.mutation_fast
def test_quoted_member_call_requires_an_unambiguous_rule_path(tmp_path: Path) -> None:
    (tmp_path / "lib.rego").write_text(
        'package lib\ndocs["base"] := "index"\ndocs["render"](x) := x\n'
    )
    (tmp_path / "app.rego").write_text(
        "package app\nimport data.lib\nentry if lib.docs.render(input)\n"
    )
    graph = parse_directory(str(tmp_path), language="rego", strict=True)
    assert {"lib:docs", "lib:docs.render"} <= graph.nodes.keys()
    calls = [e for e in graph.edges if e.source_id.startswith("app:entry.$clause")]
    assert [e.target_id for e in calls] == ["lib:docs.render"]

    (tmp_path / "other.rego").write_text("package lib.docs\nrender(x) := x\n")
    graph = parse_directory(str(tmp_path), language="rego", strict=True)
    calls = [e for e in graph.edges if e.source_id.startswith("app:entry.$clause")]
    assert len(calls) == 1 and graph.nodes[calls[0].target_id].kind == NodeKind.PROXY


@pytest.mark.mutation_fast
def test_imported_calls_and_values_in_computed_heads_keep_their_owner(tmp_path: Path) -> None:
    (tmp_path / "lib.rego").write_text(
        "package lib\nbuild(\n # argument\n x\n) := x\nready := true\n"
    )
    (tmp_path / "app.rego").write_text(
        "package app\nimport data.lib as shared\n"
        "items contains shared.build(input) if { true }\n"
        "lookup[shared.build(input)] := shared.ready if { true }\n"
        "facts contains shared.ready\n"
    )
    graph = parse_directory(str(tmp_path), language="rego", strict=True)
    assert {
        (e.source_id, e.kind, e.target_id)
        for e in graph.edges
        if e.source_id.startswith("app:") and e.target_id.startswith("lib:")
    } == {
        ("app:items.$clause@app_3_0", EdgeKind.CALLS, "lib:build"),
        ("app:lookup.$clause@app_4_0", EdgeKind.CALLS, "lib:build"),
        ("app:lookup.$clause@app_4_0", EdgeKind.REFERENCES, "lib:ready"),
        ("app:facts.$clause@app_5_0", EdgeKind.REFERENCES, "lib:ready"),
    }


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    "rule",
    [
        "entry(shared) { shared.ready }",
        "entry { some shared in input; shared.ready }",
        "entry { shared := input; shared.ready }",
        "entry(x) := shared.ready if { shared := x }",
        "entry contains shared.ready if { shared := input }",
        "entry[shared.build(input)] if { some shared in input }",
        "entry { shared.ready(input) }",
        "entry { shared.build(input, input, input) }",
        "entry { build(input) }",
        "entry { other.build(input) }",
        "entry { shared[input.key] }",
        "entry { data.lib.build(input, input) }",
        "entry { data.unknown.build(input) }",
        "entry { data.lib.ready(input) }",
    ],
)
def test_imported_rules_require_explicit_unshadowed_matching_use(tmp_path: Path, rule: str) -> None:
    (tmp_path / "lib.rego").write_text("package lib\nbuild(x) := x\nready := true\n")
    (tmp_path / "app.rego").write_text(f"package app\nimport data.lib as shared\n{rule}\n")
    graph = parse_directory(str(tmp_path), language="rego", strict=True)
    assert all(
        graph.nodes[e.target_id].kind == NodeKind.PROXY
        for e in graph.edges
        if e.source_id.startswith("app:entry.$clause")
        and e.kind in {EdgeKind.CALLS, EdgeKind.REFERENCES}
    )


@pytest.mark.mutation_fast
def test_import_aliases_are_file_local_and_rule_head_references_have_locations(
    tmp_path: Path,
) -> None:
    (tmp_path / "lib.rego").write_text("package lib\nready := true\n")
    (tmp_path / "one.rego").write_text(
        "package app\nimport data.lib as shared\nentry(x) := shared.ready if { x }\n"
    )
    (tmp_path / "two.rego").write_text("package app\nother { shared.ready }\n")
    graph = parse_directory(str(tmp_path), language="rego", strict=True)
    refs = [e for e in graph.edges if e.kind == EdgeKind.REFERENCES]
    assert len(refs) == 1
    assert refs[0].source_id == "app:entry.$clause@one_3_0" and refs[0].target_id == "lib:ready"
    assert refs[0].location is not None and refs[0].location.start_col == 12


@pytest.mark.mutation_fast
def test_negated_and_indexed_rule_references_retain_clause_sites(tmp_path: Path) -> None:
    source = tmp_path / "admission.rego"
    source.write_text(
        "package admission\n"
        "admit { not invalid }\n"
        "invalid { not allowed_keys[key] }\n"
        'allowed_keys = {"hostname"}\n'
    )

    graph = parse_file(str(source), language="rego", strict=True)
    refs = [edge for edge in graph.edges if edge.kind == EdgeKind.REFERENCES]

    assert {(edge.target_id, edge.location.start_line) for edge in refs if edge.location} == {
        ("admission:invalid", 2),
        ("admission:allowed_keys", 3),
    }
    assert all(graph.nodes[edge.source_id].name == "$clause" for edge in refs)
    engine = QueryEngine.from_graph(graph)
    assert engine.paths_between(
        "admission:admit", "admission:allowed_keys", edge_kinds=("calls", "references")
    )


def test_rule_reference_arguments_do_not_turn_callees_into_references(tmp_path: Path) -> None:
    source = tmp_path / "arguments.rego"
    source.write_text(
        "package arguments\nresult { helper(allowed) }\nhelper(value) { value }\nallowed = true\n"
    )

    graph = parse_file(str(source), language="rego", strict=True)

    assert {edge.target_id for edge in graph.edges if edge.kind == EdgeKind.REFERENCES} == {
        "arguments:allowed"
    }


@pytest.mark.mutation_fast
def test_some_domain_rule_is_not_a_local_binder(tmp_path: Path) -> None:
    source = tmp_path / "domain.rego"
    source.write_text("package p\nallowed = [true]\nallow { some x in allowed; x }\n")

    graph = parse_file(str(source), language="rego", strict=True)

    assert [edge.target_id for edge in graph.edges if edge.kind == EdgeKind.REFERENCES] == [
        "p:allowed"
    ]


def test_comprehension_local_binders_do_not_hide_outer_rule_references(tmp_path: Path) -> None:
    source = tmp_path / "comprehension.rego"
    source.write_text(
        "package p\nallowed = true\n"
        "allow { xs := [x | some allowed; allowed := true; x := allowed]; allowed }\n"
    )

    graph = parse_file(str(source), language="rego", strict=True)
    refs = [edge for edge in graph.edges if edge.kind == EdgeKind.REFERENCES]

    assert [edge.target_id for edge in refs] == ["p:allowed"]
    assert refs[0].location is not None
    assert refs[0].location.start_col == source.read_text().splitlines()[2].rindex("allowed")
