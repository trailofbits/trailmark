"""Read-only structure of resolved calls between source functions and methods."""

from __future__ import annotations

from dataclasses import dataclass

from trailmark.models.nodes import SourceLocation


@dataclass(frozen=True)
class CallMetrics:
    """Count distinct callers and callees and report direct recursion separately."""

    node_id: str
    module_id: str | None
    location: SourceLocation
    cyclomatic_complexity: int | None
    caller_count: int
    callee_count: int
    self_recursive: bool


@dataclass(frozen=True)
class CallGroup:
    """A nontrivial strongly connected component and the function pairs behind it."""

    members: tuple[str, ...]
    calls: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class CallStructure:
    """Function metrics and groups derived from distinct resolved call pairs."""

    resolved_call_pairs: int
    functions: tuple[CallMetrics, ...]
    recursive_groups: tuple[CallGroup, ...]
    module_cycles: tuple[CallGroup, ...]
