"""C++ body evidence should scan selected syntax rather than every token in Python."""

from functools import partial

import pytest
from tree_sitter import Node, Parser
from tree_sitter_language_pack import get_language

from tests.parse_work import count_work
from trailmark.models import BranchInfo, TypeRef
from trailmark.parsers._binding_index import binding_scope
from trailmark.parsers.cpp.parser import CppParser, _function_body


@binding_scope
def _body_work(
    _frontend: CppParser, function: Node, *, max_work: int | None
) -> tuple[tuple[list[BranchInfo], list[TypeRef], list[tuple[str, Node]]], int]:
    return count_work(partial(_function_body, function, "sample.cpp"), max_work=max_work)


@pytest.mark.mutation_fast
def test_empty_statements_do_not_increase_body_evidence_work() -> None:
    parser = Parser(get_language("cpp"))
    frontend = CppParser()
    work = []
    for count in (200, 8000):
        source = (
            "void run() {" + ";" * count + "if (flag) target(); auto nested = [] { hidden(); }; }"
        ).encode()
        tree = parser.parse(source)
        assert not tree.root_node.has_error
        function = tree.root_node.named_children[0]
        (branches, exceptions, calls), visits = _body_work(
            frontend,
            function,
            max_work=2 * work[0] if work else None,
        )
        assert len(branches) == 1 and not exceptions
        assert [name for name, _ in calls] == ["target"]
        assert visits > 0
        work.append(visits)
    assert work[1] <= 2 * work[0], work
