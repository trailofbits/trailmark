"""Work limits coexist with coverage and release monitoring state after errors."""

import sys
from collections.abc import Callable
from typing import Any

import pytest

from tests.parse_work import count_work

pytestmark = pytest.mark.mutation_infrastructure


def _operation(source: str) -> Callable[[], Any]:
    namespace: dict[str, Any] = {"__name__": "trailmark.work_probe"}
    exec(compile(source, "<work-probe>", "exec"), namespace)  # noqa: S102
    return namespace["run"]


def test_work_counts_include_nested_functions_and_generators() -> None:
    operation = _operation(
        "def values():\n    for value in range(20):\n        yield value\n"
        "def run():\n    return sum(values())\n"
    )
    tracer = sys.gettrace()
    tools = [sys.monitoring.get_tool(i) for i in range(6)]
    first, first_work = count_work(operation)
    second, second_work = count_work(operation)
    assert first == second == 190
    assert first_work == second_work
    assert first_work >= 40
    assert sys.gettrace() is tracer
    assert [sys.monitoring.get_tool(i) for i in range(6)] == tools


def test_work_counting_includes_a_generator_suspended_before_monitoring() -> None:
    values = _operation("def run():\n    for value in range(20):\n        yield value\n")()
    assert next(values) == 0
    result, work = count_work(lambda: sum(values))
    assert result == 190
    assert work >= 38


@pytest.mark.parametrize("failure", ["budget", "operation"])
def test_work_counting_releases_monitoring_state_after_failure(failure: str) -> None:
    operation = _operation(
        "def run():\n    for value in range(100):\n        value += 1\n"
        + ("    raise ValueError('probe')\n" if failure == "operation" else "")
    )
    tools = [sys.monitoring.get_tool(i) for i in range(6)]
    with pytest.raises(ValueError if failure == "operation" else AssertionError):
        count_work(operation, max_work=None if failure == "operation" else 10)
    assert [sys.monitoring.get_tool(i) for i in range(6)] == tools
    assert count_work(_operation("def run():\n    return 42\n"))[0] == 42
