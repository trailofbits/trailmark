"""Structural diff between two Trailmark code graphs.

Used by the ``trailmark diff`` CLI and programmatically via
``QueryEngine.diff_against``. Operates on ``CodeGraph`` objects
directly, so callers don't have to export to JSON first.

Produces a security-oriented diff: what nodes, edges, and entrypoints
changed between two snapshots. Designed for PR-review / release-audit
workflows where "did my attack surface change?" is the question.
"""

from __future__ import annotations

import subprocess
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

from trailmark.analysis._diff_errors import ErrorIndex
from trailmark.analysis._diff_evidence import EvidenceContext, compare_evidence
from trailmark.models.annotations import EntrypointTag
from trailmark.models.edges import CodeEdge
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, TypeRef


def compute_diff(before: CodeGraph, after: CodeGraph) -> dict[str, Any]:
    """Return a structured diff between two graphs.

    Fields:
        - ``source_coverage``: per-language inspected-file counts for each side.
        - ``summary_delta``: counts (nodes, edges, entrypoints) with
          before/after/delta.
        - ``nodes``: ``{added, removed, modified}`` node entries.
        - ``edges``: ``{added, removed}`` entries keyed by endpoints, kind,
          and confidence. A confidence change is a removal and an addition.
        - ``entrypoints``: ``{added, removed, modified}`` entrypoint entries
          with trust/asset before/after.
        - ``annotations``, ``call_sites``, ``relationship_guards``, ``parse_diagnostics``,
          ``entrypoint_evidence``: portable semantic multiset changes.
        - ``subgraphs``: membership changes and named-set creation/deletion.
    """
    earlier, later = EvidenceContext(before), EvidenceContext(after)
    return {
        "source_coverage": {
            "before": dict(before.source_file_counts),
            "after": dict(after.source_file_counts),
        },
        "summary_delta": _diff_summary(before, after),
        "nodes": _diff_nodes(earlier, later),
        "edges": _diff_edges(before, after),
        "entrypoints": _diff_entrypoints(before, after),
        **compare_evidence(earlier, later),
    }


def _diff_summary(before: CodeGraph, after: CodeGraph) -> dict[str, Any]:
    metrics = {
        "nodes": (len(before.nodes), len(after.nodes)),
        "edges": (len(before.edges), len(after.edges)),
        "entrypoints": (len(before.entrypoints), len(after.entrypoints)),
    }
    delta: dict[str, Any] = {}
    for key, (b, a) in metrics.items():
        if b != a:
            delta[key] = {"before": b, "after": a, "delta": a - b}
    return delta


def _diff_nodes(earlier: EvidenceContext, later: EvidenceContext) -> dict[str, Any]:
    before, after = earlier.graph, later.graph
    left, right = ErrorIndex(earlier), ErrorIndex(later)
    before_ids = set(before.nodes.keys())
    after_ids = set(after.nodes.keys())

    added_ids = sorted(after_ids - before_ids)
    removed_ids = sorted(before_ids - after_ids)
    shared_ids = before_ids & after_ids

    modified: dict[str, dict[str, Any]] = {}
    for nid in sorted(shared_ids):
        changes = _compare_units(before.nodes[nid], after.nodes[nid])
        old = before.parameter_bindings.get(nid)
        new = after.parameter_bindings.get(nid)
        if old != new:
            changes["parameter_bindings"] = {
                "before": [asdict(slot) for slot in old] if old is not None else None,
                "after": [asdict(slot) for slot in new] if new is not None else None,
            }
        if changes:
            modified[nid] = changes
        previous, current = left.summary(nid), right.summary(nid)
        if previous != current:
            modified.setdefault(nid, {})["error_evidence"] = {"before": previous, "after": current}

    return {
        "added": [_unit_summary(after.nodes[n]) for n in added_ids],
        "removed": [_unit_summary(before.nodes[n]) for n in removed_ids],
        "modified": [{"id": nid, "changes": changes} for nid, changes in modified.items()],
    }


def _unit_summary(unit: CodeUnit) -> dict[str, Any]:
    return {
        "id": unit.id,
        "name": unit.name,
        "kind": unit.kind.value,
        "file": unit.location.file_path,
        "cyclomatic_complexity": unit.cyclomatic_complexity,
    }


def _unit_properties(unit: CodeUnit) -> dict[str, Any]:
    return {
        "name": unit.name,
        "kind": unit.kind.value,
        "origin": unit.origin.value,
        "cyclomatic_complexity": unit.cyclomatic_complexity,
        "parameters": [parameter.name for parameter in unit.parameters],
        **_signature(unit),
        "attributes": dict(unit.attributes),
        "exception_events": _exception_events(unit),
        "line_span": max(0, unit.location.end_line - unit.location.start_line + 1),
    }


def _compare_units(before: CodeUnit, after: CodeUnit) -> dict[str, Any]:
    old, new = _unit_properties(before), _unit_properties(after)
    return {
        field: {"before": value, "after": new[field]}
        for field, value in old.items()
        if value != new[field]
    }


def _type_summary(ref: TypeRef | None, *, depth: int = 0) -> dict[str, Any] | None:
    if ref is None:
        return None
    if depth > 128:
        raise ValueError("Diff type nesting exceeds 128")
    return {
        "name": ref.name,
        "module": ref.module,
        "generic_args": [_type_summary(arg, depth=depth + 1) for arg in ref.generic_args],
    }


def _exception_events(unit: CodeUnit) -> list[dict[str, Any]]:
    """Compare semantic syntax evidence without treating moved lines as changes."""
    return [
        {
            "kind": event.kind.value,
            "syntax": event.syntax,
            "expression": event.expression,
            "types": [_type_summary(ref) for ref in event.types],
            "protected": event.protected_region is not None,
            "confidence": event.confidence.value,
        }
        for event in unit.exception_events
    ]


def _signature(unit: CodeUnit) -> dict[str, Any]:
    return {
        "parameter_types": [_type_summary(p.type_ref) for p in unit.parameters],
        "parameter_defaults": [p.default for p in unit.parameters],
        "return_type": _type_summary(unit.return_type),
        "exception_types": [_type_summary(ref) for ref in unit.exception_types],
        "type_parameters": [
            {
                "name": p.name,
                "constraints": [_type_summary(ref) for ref in p.constraints],
                "default": _type_summary(p.default),
                "variance": p.variance,
            }
            for p in unit.type_parameters
        ],
    }


def _diff_edges(before: CodeGraph, after: CodeGraph) -> dict[str, Any]:
    before_set = {_edge_key(e) for e in before.edges}
    after_set = {_edge_key(e) for e in after.edges}
    added = sorted(after_set - before_set)
    removed = sorted(before_set - after_set)
    return {
        "added": [_edge_key_to_dict(k) for k in added],
        "removed": [_edge_key_to_dict(k) for k in removed],
    }


def _edge_key(edge: CodeEdge) -> tuple[str, str, str, str]:
    return (edge.source_id, edge.target_id, edge.kind.value, edge.confidence.value)


def _edge_key_to_dict(key: tuple[str, str, str, str]) -> dict[str, str]:
    source, target, kind, confidence = key
    return {"source": source, "target": target, "kind": kind, "confidence": confidence}


def _diff_entrypoints(before: CodeGraph, after: CodeGraph) -> dict[str, Any]:
    before_ids = set(before.entrypoints.keys())
    after_ids = set(after.entrypoints.keys())
    added_ids = sorted(after_ids - before_ids)
    removed_ids = sorted(before_ids - after_ids)
    shared_ids = before_ids & after_ids

    modified: list[dict[str, Any]] = []
    for nid in sorted(shared_ids):
        b_tag = before.entrypoints[nid]
        a_tag = after.entrypoints[nid]
        if asdict(b_tag) != asdict(a_tag):
            modified.append(
                {
                    "id": nid,
                    "before": _ep_summary(b_tag),
                    "after": _ep_summary(a_tag),
                }
            )

    return {
        "added": [{"id": nid, **_ep_summary(after.entrypoints[nid])} for nid in added_ids],
        "removed": [{"id": nid, **_ep_summary(before.entrypoints[nid])} for nid in removed_ids],
        "modified": modified,
    }


def _ep_summary(tag: EntrypointTag) -> dict[str, Any]:
    return {
        "kind": tag.kind.value,
        "trust_level": tag.trust_level.value,
        "asset_value": tag.asset_value.value,
        "description": tag.description,
    }


def _format_summary(summary: dict[str, Any]) -> str:
    lines = ["Summary:"] if summary else []
    for key in ("nodes", "edges", "entrypoints"):
        if key in summary:
            result = summary[key]
            lines.append(f"  {key}: {result['before']} -> {result['after']} ({result['delta']:+})")
    return "\n".join(lines)


def _format_nodes(nodes: dict[str, Any]) -> str:
    sections = []
    for operation, sign in (("added", "+"), ("removed", "-"), ("modified", "~")):
        records = nodes.get(operation, [])
        if not records:
            continue
        lines = [f"{operation.title()} nodes ({len(records)}):"]
        lines.extend(_format_node(record, sign) for record in records[:20])
        if len(records) > 20:
            lines.append(f"  ... and {len(records) - 20} more")
        sections.append("\n".join(lines))
    return "\n\n".join(sections)


def _format_node(record: dict[str, Any], sign: str) -> str:
    if sign != "~":
        return f"  {sign} {record['id']}  ({record['kind']}, {record['file']})"
    text = f"  ~ {record['id']}  ({', '.join(record['changes'])})"
    complexity = record["changes"].get("cyclomatic_complexity")
    if complexity:
        text += f"\n      complexity: {complexity['before']} -> {complexity['after']}"
    return text


def _format_entrypoints(entrypoints: dict[str, Any]) -> str:
    lines = []
    for operation, sign in (("added", "+"), ("removed", "-")):
        for record in entrypoints.get(operation, []):
            lines.append(
                f"  {sign} entrypoint {record['id']}  "
                f"({record['kind']}, trust={record['trust_level']}, asset={record['asset_value']})"
            )
    for record in entrypoints.get("modified", []):
        lines.append(f"  ~ entrypoint {record['id']}")
        for field, label in (("trust_level", "trust"), ("asset_value", "asset")):
            if record["before"][field] != record["after"][field]:
                lines.append(
                    f"      {label}: {record['before'][field]} -> {record['after'][field]}"
                )
    return "\n".join(["Attack surface:", *lines]) if lines else ""


def _format_evidence(diff: dict[str, Any]) -> str:
    lines = []
    sections = (
        ("edges", "Edges"),
        ("annotations", "Annotations"),
        ("call_sites", "Call sites"),
        ("relationship_guards", "Relationship guards"),
        ("parse_diagnostics", "Parse diagnostics"),
        ("entrypoint_evidence", "Entrypoint evidence"),
    )
    for key, label in sections:
        records = diff.get(key, {})
        added, removed = len(records.get("added", [])), len(records.get("removed", []))
        if added or removed:
            lines.append(f"{label}: +{added}  -{removed}")
    for name, records in sorted(diff.get("subgraphs", {}).items()):
        state = " (created)" if records["created"] else " (deleted)" if records["deleted"] else ""
        lines.append(
            f"Subgraph {name}{state}: +{len(records['added'])}  -{len(records['removed'])}"
        )
    return "\n".join(lines)


def format_diff(diff: dict[str, Any]) -> str:
    """Render structural and semantic evidence changes as a human-readable report."""
    sections = [
        _format_summary(diff.get("summary_delta", {})),
        _format_nodes(diff.get("nodes", {})),
        _format_entrypoints(diff.get("entrypoints", {})),
        _format_evidence(diff),
    ]
    return "\n\n".join(section for section in sections if section) or "No structural changes."


@contextmanager
def git_worktree(repo: Path, ref: str) -> Generator[Path, None, None]:
    """Materialize ``ref`` from ``repo`` as a temporary worktree.

    Uses ``git worktree add`` which is non-destructive to the primary
    working tree. The worktree is removed when the context exits.
    """
    repo = repo.resolve()
    if not (repo / ".git").exists() and not (repo / ".git").is_file():
        msg = f"Not a git repository: {repo}"
        raise ValueError(msg)
    with tempfile.TemporaryDirectory(prefix="trailmark-worktree-") as tmp:
        worktree_path = Path(tmp) / "wt"
        subprocess.run(  # noqa: S603
            ["git", "worktree", "add", "--detach", str(worktree_path), ref],  # noqa: S607
            cwd=str(repo),
            check=True,
            capture_output=True,
        )
        try:
            yield worktree_path
        finally:
            subprocess.run(  # noqa: S603
                ["git", "worktree", "remove", "--force", str(worktree_path)],  # noqa: S607
                cwd=str(repo),
                check=False,
                capture_output=True,
            )
