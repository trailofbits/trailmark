"""Associate PostgreSQL registrations with source declarations, without executing DDL."""

from __future__ import annotations

from trailmark.models.entrypoints import EntrypointEvidence
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, NodeKind


def record_sql_triggers(graph: CodeGraph) -> None:
    """Only zero-argument functions returning trigger can receive data-change events."""
    state = graph._parse_state
    if not state.sql_triggers:
        return
    modules = {
        u.location.file_path: u.id for u in graph.nodes.values() if u.kind == NodeKind.MODULE
    }
    functions: dict[tuple[str, str | None, str], list[CodeUnit]] = {}
    for unit in graph.nodes.values():
        if unit.kind != NodeKind.FUNCTION or not (fact := state.sql_functions.get(unit.location)):
            continue
        root = modules[unit.location.file_path].rpartition("::")[0]
        for schema in (fact.schema, None):
            functions.setdefault((root, schema, fact.name), []).append(unit)

    for trigger in state.sql_triggers:
        source = modules[trigger.location.file_path]
        root = source.rpartition("::")[0]
        matches = functions.get((root, trigger.schema, trigger.function), [])
        targets = [u.id for u in matches if state.sql_functions[u.location].returns_trigger]
        binding = "unresolved" if not targets else "resolved" if len(matches) == 1 else "ambiguous"
        unresolved = ["runtime_activation", "migration_order"]
        if trigger.schema is None:
            unresolved.append("search_path")
        if binding != "resolved":
            unresolved.append("target_selection")
        for target in targets or [None]:
            graph.add_entrypoint_evidence(
                EntrypointEvidence(
                    target,
                    "language",
                    "postgresql.trigger",
                    trigger.location,
                    source_id=source,
                    symbol=trigger.symbol,
                    binding=binding,
                    details=(
                        ("trigger", trigger.name),
                        ("relation", trigger.relation),
                        ("argument_count", trigger.argument_count),
                    ),
                    unresolved=tuple(unresolved),
                )
            )
