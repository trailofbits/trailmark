"""Cached subtree captures retain their root and avoid repeated ancestor walks."""

import pytest
from tree_sitter import Node, Parser
from tree_sitter_language_pack import get_language

from tests.parse_work import count_work
from trailmark.parsers._binding_index import (
    binding_scope,
    capture_nodes,
    child_syntax_nodes,
    index_tree,
)
from trailmark.parsers.cpp.parser import CppParser

_TYPES = frozenset({"compound_statement", "call_expression"})


@binding_scope
def _function_names(frontend: CppParser, root: Node) -> list[Node]:
    return child_syntax_nodes(
        root, "identifier", frozenset({"function_declarator", "missing_grammar_node"})
    )


@pytest.mark.mutation_fast
def test_child_captures_use_named_parents_and_ignore_absent_grammar_nodes() -> None:
    frontend = CppParser()
    root = frontend._parser.parse(b"void first(int argument){} void second(){}").root_node
    assert [node.text for node in _function_names(frontend, root)] == [b"first", b"second"]


@binding_scope
def _capture_work(
    frontend: CppParser, root: Node, subtree: Node, *, max_work: int
) -> tuple[list[Node] | None, int]:
    language = frontend._parser.language
    assert language is not None
    index_tree(root, _TYPES)
    return count_work(lambda: capture_nodes(subtree, language, _TYPES), max_work=max_work)


@pytest.mark.mutation_fast
def test_subtree_captures_include_the_root_without_rechecking_every_ancestor() -> None:
    parser = Parser(get_language("cpp"))
    frontend = CppParser()
    work = []
    for depth in (24, 192):
        source = (
            b"void run(){"
            + b"if(flag){" * depth
            + b"target();"
            + b"}" * depth
            + b"}void after(){outside();}"
        )
        root = parser.parse(source).root_node
        assert not root.has_error
        body = root.named_children[0].child_by_field_name("body")
        assert body is not None
        found, visits = _capture_work(
            frontend, root, body, max_work=12 * work[0] if work else 20_000
        )
        assert found is not None and body in found
        assert len(found) == depth + 2
        assert sum(node.type == "compound_statement" for node in found) == depth + 1
        assert [node.text for node in found if node.type == "call_expression"] == [b"target()"]
        assert visits > 0
        work.append(visits)
    # Eight times as many nested scopes should take linear, not quadratic, work.
    assert work[1] <= 12 * work[0], work
