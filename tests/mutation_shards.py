"""Schedule coverage-selected mutants without changing their test lists."""

from __future__ import annotations

from collections import defaultdict
from itertools import batched
from pathlib import Path
from typing import Any

from pytest_gremlins.instrumentation.gremlin import Gremlin

from tests.mutation_coverage import select_tests
from tests.mutation_order import prioritize_tests

# Each file lists its mutations in the pinned transformer's order. Entries are
# [one-based shard, zero-based position in that shard's execution queue].
Assignments = dict[str, list[list[int]]]


def by_source(gremlins: list[Gremlin], root: Path) -> dict[str, list[Gremlin]]:
    files: dict[str, list[Gremlin]] = defaultdict(list)
    for gremlin in gremlins:
        files[gremlin.file_path].append(gremlin)
    return {
        (root / path).resolve().relative_to(root).as_posix(): mutants
        for path, mutants in sorted(files.items())
    }


def ordered_tests(
    plan: dict[str, Any], source: str, line: int, order: str, root: Path
) -> list[str]:
    """Full-pool fallbacks keep the validated collection order."""
    tests = plan["tests"]
    selected = select_tests(plan, source, line, tests, root=root)
    if selected != tests and order == "component":
        relative = (root / source).resolve().relative_to(root).as_posix()
        return prioritize_tests(relative, selected)
    return selected


def schedule(
    files: dict[str, list[Gremlin]],
    plan: dict[str, Any],
    *,
    root: Path,
    order: str,
    shards: int,
    reviewed: bool,
) -> dict[str, Any]:
    """Place full fallbacks individually, then deal bounded groups largest first."""
    pool = plan["tests"]
    groups: dict[tuple[str, ...], list[tuple[str, int]]] = defaultdict(list)
    full = []
    for path in sorted(files):
        selections: dict[int, tuple[str, ...] | None] = {}
        for ordinal, mutant in enumerate(files[path]):
            line = mutant.line_number
            if line not in selections:
                tests = ordered_tests(plan, path, line, order, root)
                selections[line] = None if tests == pool else tuple(tests)
            key = selections[line]
            if key is None:
                full.append((path, ordinal))
            else:
                groups[key].append((path, ordinal))

    files_out: Assignments = {path: [[] for _ in mutants] for path, mutants in files.items()}
    load = [0] * shards
    counts = [0] * shards

    def place(cost: int, batch: tuple[tuple[str, int], ...], used: set[int]) -> None:
        # Spread split batches over distinct queues before reusing a shard.
        if len(used) == shards:
            used.clear()
        target = min(range(shards), key=lambda i: (i in used, load[i], counts[i], i))
        used.add(target)
        for path, ordinal in batch:
            files_out[path][ordinal] = [target + 1, counts[target]]
            counts[target] += 1
        load[target] += cost

    for member in full:
        place(len(pool), (member,), set())

    # Never make one group heavier than a complete pool. Stable source order
    # breaks ties without depending on absolute checkout paths or worker timings.
    batches = []
    for selection, members in groups.items():
        size = min(4 if reviewed else 8, len(pool) // len(selection))
        used: set[int] = set()
        for batch in batched(members, size):
            batches.append((len(selection) * len(batch), batch, used))
    batches.sort(key=lambda item: (-item[0], item[1]))
    for cost, batch, used in batches:
        place(cost, batch, used)
    return {"version": 1, "shards": shards, "files": files_out}


def validate_assignments(manifest: Any, count: int, sources: set[str]) -> Assignments:
    """Check every queue before accepting any shard, including empty ones."""
    if (
        not isinstance(manifest, dict)
        or type(manifest.get("version")) is not int
        or manifest["version"] != 1
        or type(manifest.get("shards")) is not int
        or manifest["shards"] != count
        or not isinstance(manifest.get("files"), dict)
        or manifest["files"].keys() - sources
    ):
        raise ValueError("Invalid mutation shard plan")
    positions: dict[int, list[int]] = defaultdict(list)
    for rows in manifest["files"].values():
        if not isinstance(rows, list) or not rows:
            raise ValueError("Invalid mutation shard inventory")
        for row in rows:
            if (
                not isinstance(row, list)
                or len(row) != 2
                or any(type(value) is not int for value in row)
                or not 1 <= row[0] <= count
            ):
                raise ValueError("Invalid mutation shard assignment")
            positions[row[0]].append(row[1])
    if any(sorted(queue) != list(range(len(queue))) for queue in positions.values()):
        raise ValueError("Duplicate or missing mutation shard position")
    return manifest["files"]


def assigned_mutants(
    assignments: Assignments, path: str, mutants: list[Gremlin], index: int
) -> list[tuple[int, Gremlin]]:
    """Match all ordinals against the actual source before filtering this file."""
    rows = assignments.get(path, [])
    if len(rows) != len(mutants):
        raise ValueError(f"Mutation shard inventory does not match source: {path}")
    return [
        (position, mutant)
        for (target, position), mutant in zip(rows, mutants, strict=True)
        if target == index
    ]


def planned_shard(
    files: dict[str, list[Gremlin]], manifest: Any, shard: tuple[int, int]
) -> list[Gremlin]:
    index, count = shard
    assignments = validate_assignments(manifest, count, set(files))
    queued = [
        item
        for path, mutants in files.items()
        for item in assigned_mutants(assignments, path, mutants, index)
    ]
    return [mutant for _, mutant in sorted(queued, key=lambda item: item[0])]
