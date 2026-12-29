"""Every registered frontend retains invocation evidence or declares its applicability."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from tree_sitter import Parser
from tree_sitter_language_pack import get_language

from tests.kat_runner import fixture_pair
from tests.test_kat_parsers import PARSER_FIXTURES
from trailmark.models.constraint_support import constraint_support_for
from trailmark.models.edges import EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.parse import parse_file, supported_languages
from trailmark.parsers._call_sites import _collect_syntax, _located_syntax, _signature_declarations

pytestmark = pytest.mark.mutation_fast


@pytest.mark.parametrize(("language", "basename"), PARSER_FIXTURES)
def test_all_frontend_call_occurrences_keep_provenance(language: str, basename: str) -> None:
    path, _ = fixture_pair(language, basename)
    graph = parse_file(str(path), language)
    if language in {
        "python",
        "php",
        "c",
        "go",
        "rust",
        "java",
        "solidity",
        "javascript",
        "typescript",
    }:
        if basename == "taxonomy" or basename == "Taxonomy":
            assert graph.parameter_bindings
        for node_id, profile in graph.parameter_bindings.items():
            assert tuple(slot.name for slot in profile) == tuple(
                slot.name for slot in graph.nodes[node_id].parameters
            )
    else:
        assert graph.parameter_bindings == {}
    calls = {
        (edge.source_id, edge.location)
        for edge in graph.edges
        if edge.kind == EdgeKind.CALLS and edge.location is not None
    }
    sites = {(site.caller_id, site.location) for site in graph.call_sites.values()}
    assert calls <= sites
    assert {
        (site.caller_id, site.location)
        for site in graph.call_sites.values()
        if site.execution == "call"
    } <= calls
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    for key, site in graph.call_sites.items():
        assert key == site.id
        assert site.source_sha256 == digest
        assert tuple(argument.index for argument in site.arguments) == tuple(
            range(len(site.arguments))
        )
        for argument in site.arguments:
            assert argument.expression
        if site.execution != "call":
            assert site.gaps
        if language == "masm":
            assert "argument_syntax_unavailable" in site.gaps
    if constraint_support_for(language).call_sites in {"not_applicable", "unsupported"}:
        assert not calls
        assert not sites


def test_taxonomy_matrix_covers_every_registered_frontend() -> None:
    assert {language for language, _ in PARSER_FIXTURES} == set(supported_languages())


@pytest.mark.parametrize(
    ("language", "filename", "source"),
    [
        ("func", "app.fc", "() target(int x) { }\n() caller() { target(7); }\n"),
        (
            "move",
            "app.move",
            "module 0x1::app { fun target(x: u64) {} fun caller() { target(7); } }",
        ),
        ("tact", "app.tact", "fun target(x: Int) {}\nfun caller() { target(7); }\n"),
    ],
)
def test_nonempty_operands_in_frontends_with_empty_taxonomy_calls(
    tmp_path: Path, language: str, filename: str, source: str
) -> None:
    path = tmp_path / filename
    path.write_text(source)
    graph = parse_file(str(path), language)
    assert any(
        argument.expression == "7"
        for site in graph.call_sites.values()
        for argument in site.arguments
    )


@pytest.mark.parametrize(
    ("language", "basename"),
    [
        pair
        for pair in PARSER_FIXTURES
        if pair[0]
        not in {
            "masm",
            "func",
            "move",
            "tact",
            "proto",
            "thrift",
            "graphql",
            "sql",
            "rocq",
            "tlaplus",
            "tamarin",
            "proverif",
        }
        and pair[1] not in {"verus_calls", "verus_declarations"}
    ],
)
def test_runtime_taxonomies_retain_nonempty_operands(language: str, basename: str) -> None:
    path, _ = fixture_pair(language, basename)
    graph = parse_file(str(path), language)
    assert any(site.arguments for site in graph.call_sites.values())


def test_direct_and_full_call_span_lookup_choose_the_same_outer_node_on_a_tie() -> None:
    source = b"x"
    root = Parser(get_language("bash")).parse(source).root_node
    command = root.named_children[0]
    assert root.start_point == command.start_point and root.end_point == command.end_point
    assert root.named_child_count == command.named_child_count
    graph = CodeGraph(language="bash")
    declarations = _signature_declarations(graph, "sample.sh")
    assert declarations == {}
    span = (0, 0, 0, 1)
    assert _located_syntax(root, {span}) == {span: root}
    # A zero-width request forces the full walk for the same positive-width span.
    assert _collect_syntax(root, graph, declarations, {span, (0, 0, 0, 0)}, source) == {span: root}


@pytest.mark.parametrize(("start", "end"), [(None, 1), (0, None)])
def test_direct_lookup_skips_spans_missing_either_column(
    start: int | None, end: int | None
) -> None:
    root = Parser(get_language("javascript")).parse(b"x").root_node
    assert _located_syntax(root, {(0, start, 0, end)}) == {}


@pytest.mark.parametrize(("start", "end"), [(0, 0), (1, 0)])
def test_direct_lookup_defers_nonpositive_spans_to_the_full_walk(start: int, end: int) -> None:
    root = Parser(get_language("javascript")).parse(b"x").root_node
    assert _located_syntax(root, {(0, start, 0, end)}) is None
