"""Deterministic Python work counts for parser and analysis regressions."""

import sys
from collections.abc import Callable
from pathlib import Path
from types import CodeType

from trailmark.models import CodeGraph
from trailmark.parse import parse_file


def count_work[T](operation: Callable[[], T], *, max_work: int | None = None) -> tuple[T, int]:
    """Count application line events, including code instrumented in temporary files.

    This measures Python traversal work; native grammar execution is excluded.
    An optional work budget also bounds nonterminating Python traversals.
    """
    work = 0
    monitoring = sys.monitoring
    for tool_id in range(6):
        if monitoring.get_tool(tool_id) is None:
            monitoring.use_tool_id(tool_id, "trailmark-work")
            break
    else:
        raise RuntimeError("No Python monitoring tool ID is available for work counting")
    observed: set[CodeType] = set()

    def count(code: CodeType, line: int) -> None:
        nonlocal work
        work += 1
        if max_work is not None and work > max_work:
            raise AssertionError(f"Application exceeded its {max_work} line-event work budget")

    def select(code: CodeType, offset: int) -> object:
        if sys._getframe(1).f_globals.get("__name__", "").startswith("trailmark."):
            observed.add(code)
            monitoring.set_local_events(tool_id, code, monitoring.events.LINE)
        return monitoring.DISABLE

    try:
        monitoring.register_callback(tool_id, monitoring.events.PY_START, select)
        monitoring.register_callback(tool_id, monitoring.events.PY_RESUME, select)
        monitoring.register_callback(tool_id, monitoring.events.LINE, count)
        monitoring.set_events(tool_id, monitoring.events.PY_START | monitoring.events.PY_RESUME)
        result = operation()
    finally:
        monitoring.set_events(tool_id, 0)
        for code in observed:
            monitoring.set_local_events(tool_id, code, 0)
        monitoring.register_callback(tool_id, monitoring.events.PY_START, None)
        monitoring.register_callback(tool_id, monitoring.events.PY_RESUME, None)
        monitoring.register_callback(tool_id, monitoring.events.LINE, None)
        monitoring.free_tool_id(tool_id)
    return result, work


def parse_work(
    path: Path, *, language: str | None = None, max_work: int | None = None
) -> tuple[CodeGraph, int]:
    """Count parser work and optionally bound nonterminating Python traversals."""
    return count_work(lambda: parse_file(str(path), language), max_work=max_work)
