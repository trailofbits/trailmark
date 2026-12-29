"""Keep assignment and order independent of the checkout and previous outcomes."""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from pytest_gremlins.instrumentation.gremlin import Gremlin

from tests.mutation_shards import by_source, ordered_tests, planned_shard, schedule

pytestmark = pytest.mark.mutation_infrastructure


def _mutants(path: str, lines: list[int]) -> list[Gremlin]:
    return [
        Gremlin(f"{path}-{index}", path, line, ast.Constant(0), ast.Constant(1), "op", "0 to 1")
        for index, line in enumerate(lines)
    ]


@pytest.fixture
def plan() -> dict[str, Any]:
    return {
        "tests": [f"test_{name}.py::test" for name in "abcdefgh"],
        "locations": {"a.py": {"1": [0], "2": [0, 1, 2], "3": [0, 1]}, "b.py": {"1": [0, 1]}},
        "imported": {"a.py": [3]},
        "uncertain": [],
        "collection_uncertain": False,
    }


@pytest.mark.parametrize(("reviewed", "limit"), [(True, 4), (False, 8)])
def test_caps_and_full_fallbacks(
    tmp_path: Path, plan: dict[str, Any], reviewed: bool, limit: int
) -> None:
    # Six full-pool fallbacks, eight identical one-test selections, then
    # four selections of three tests (at most two fit in an eight-test pool).
    files = {"a.py": _mutants("a.py", [1] * 8 + [2] * 4 + [3] * 3 + [4] * 3)}
    manifest = schedule(files, plan, root=tmp_path, order="component", shards=3, reviewed=reviewed)
    queues = [planned_shard(files, manifest, (i, 3)) for i in range(1, 4)]
    assert all(len(q) >= 2 and all(g.line_number >= 3 for g in q[:2]) for q in queues)
    for line, expected in ((1, limit), (2, 2)):
        assert max(sum(g.line_number == line for g in q) for q in queues) == expected
    assert Counter(g.gremlin_id for q in queues for g in q) == Counter(
        g.gremlin_id for g in files["a.py"]
    )


def test_only_identical_ordered_tests_share_a_batch(tmp_path: Path, plan: dict[str, Any]) -> None:
    plan["imported"] = {}
    plan["uncertain"] = [4, 0]
    files = {"a.py": _mutants("a.py", [3]), "b.py": _mutants("b.py", [1])}
    a, b, _, _, extra, *_ = plan["tests"]
    assert ordered_tests(plan, "a.py", 3, "component", tmp_path) == [a, b, extra]
    assert ordered_tests(plan, "b.py", 1, "component", tmp_path) == [b, a, extra]
    for order, sizes in (("component", [1, 1]), ("collection", [2, 0])):
        manifest = schedule(files, plan, root=tmp_path, order=order, shards=2, reviewed=True)
        assert [len(planned_shard(files, manifest, (i, 2))) for i in (1, 2)] == sizes


def test_layout_is_portable_and_stable(tmp_path: Path, plan: dict[str, Any]) -> None:
    def layout(root: Path, paths: str) -> dict[str, Any]:
        mutants = [g for name in paths for g in _mutants(str(root / f"{name}.py"), [1, 2, 3])]
        return schedule(
            by_source(mutants, root), plan, root=root, order="component", shards=3, reviewed=True
        )

    assert layout(tmp_path / "first", "ab") == layout(tmp_path / "second", "ba")


@pytest.mark.parametrize(
    "files",
    [
        {},
        {"a.py": [[1, 0]]},
        {"a.py": [[1, 0], [2, 0], [1, 1]]},
        {"a.py": [[1, 0], [2, 0]], "other.py": [[1, 1]]},
        {"a.py": [[1, 0], [1, 0]]},
        {"a.py": [[1, 0], [2, 1]]},
        {"a.py": [[1, 0], [3, 0]]},
        {"a.py": [[1, 0], [False, 0]]},
        {"a.py": [[1, 0], [2]]},
    ],
)
def test_rejects_bad_assignments_even_outside_requested_shard(files: dict[str, Any]) -> None:
    source = {"a.py": _mutants("a.py", [1, 2])}
    with pytest.raises(ValueError, match="mutation shard|Mutation shard"):
        planned_shard(source, {"version": 1, "shards": 2, "files": files}, (1, 2))
