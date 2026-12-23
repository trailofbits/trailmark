"""Keep focused unit tests ahead of expensive integration without dropping tests."""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest

from tests.mutation_order import prioritize_tests, relative_node_ids

pytestmark = pytest.mark.mutation_infrastructure


@pytest.mark.parametrize(
    ("source", "focused"),
    [
        ("tree_sitter_custom/verus/__init__.py", "test_verus_grammar.py"),
        ("parsers/rust/parser.py", "test_rust_parser.py"),
        ("parsers/rust/_scopes.py", "test_rust_local_items.py"),
        ("parsers/lean/_syntax.py", "test_lean_parser.py"),
        ("parsers/_declarations.py", "test_declaration_identity.py"),
        ("parsers/c/_macros.py", "test_c_macros.py"),
        ("parsers/fstar/_semantics.py", "test_fstar_parser.py"),
        ("parsers/rego/parser.py", "test_rego_rule_references.py"),
        ("parsers/python/parser.py", "test_python_parser.py"),
        ("parsers/_common.py", "test_common_parser.py"),
        ("_source_context.py", "test_source_context.py"),
        ("models/nodes.py", "test_models.py"),
        ("models/_fast_init.py", "test_fast_init.py"),
        ("models/snapshot.py", "test_snapshots.py"),
        ("models/binary.py", "test_binary_models.py"),
        ("storage/graph_store.py", "test_storage.py"),
        ("storage/binary_index.py", "test_binary_models.py"),
        ("query/api.py", "test_query.py"),
        ("analysis/entrypoints.py", "test_entrypoints.py"),
        ("analysis/_callable_references.py", "test_callable_references.py"),
        ("analysis/_reference_literals.py", "test_reference_literals.py"),
        ("analysis/_python_decorators.py", "test_python_decorator_bindings.py"),
    ],
)
def test_component_first_retains_every_test(source: str, focused: str) -> None:
    integration = "tests/test_integration.py::test_cross_component"
    unit = f"tests/{focused}::test_boundary[ZERO]"
    ids = [integration, unit, "tests/test_kat_parsers.py::test_parser_snapshot[rust-taxonomy]"]
    ordered = prioritize_tests(f"/checkout/src/trailmark/{source}", ids)
    assert ordered == [unit, integration, ids[2]]
    assert Counter(ordered) == Counter(ids)


def test_unknown_component_keeps_collection_order() -> None:
    ids = ["tests/test_other.py::test_one", "tests/test_integration.py::test_two"]
    assert prioritize_tests("src/trailmark/new_feature.py", ids) == ids


def test_snapshot_units_precede_general_models_without_dropping_fallbacks() -> None:
    ids = [
        "tests/test_models.py::test_node",
        "tests/test_query.py::test_roundtrip",
        "tests/test_snapshots.py::test_bad_digest",
        "tests/test_snapshots.py::test_location[ZERO]",
        "tests/test_binary_snapshots.py::test_proxy_roundtrip",
    ]
    assert prioritize_tests("src/trailmark/models/snapshot.py", ids) == [
        ids[2],
        ids[3],
        ids[4],
        ids[0],
        ids[1],
    ]


def test_callable_boundaries_precede_integration_without_dropping_fallbacks() -> None:
    ids = [
        "tests/test_integration.py::test_end_to_end",
        "tests/test_php_callables.py::test_acquisition",
        "tests/test_callable_binding_boundaries.py::test_import_budget",
        "tests/test_callable_references.py::test_argument",
    ]
    assert prioritize_tests("src/trailmark/analysis/_callable_references.py", ids) == [
        ids[3],
        ids[2],
        ids[1],
        ids[0],
    ]


def test_decorator_units_precede_framework_tests_and_keep_fallbacks() -> None:
    ids = [
        "tests/test_integration.py::test_end_to_end",
        "tests/test_entrypoints.py::test_route",
        "tests/test_python_decorator_bindings.py::test_alias",
        "tests/test_callable_references.py::test_reference",
        "tests/test_python_decorator_bindings.py::test_shadow",
    ]
    assert prioritize_tests("src/trailmark/analysis/_python_decorators.py", ids) == [
        ids[2],
        ids[4],
        ids[1],
        ids[0],
        ids[3],
    ]


def test_parameter_ids_are_preserved_exactly(tmp_path: Path) -> None:
    ids = [
        f"{tmp_path}/tests/test_values.py::test_value[ONE]",
        f"{tmp_path}/tests/test_values.py::test_value[TWO]",
        "tests/test_values.py::test_value[spaces [INNER]]",
    ]
    assert relative_node_ids(ids, tmp_path) == [
        "tests/test_values.py::test_value[ONE]",
        "tests/test_values.py::test_value[TWO]",
        ids[2],
    ]
