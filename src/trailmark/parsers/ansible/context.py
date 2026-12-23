"""Propagate declared play and delegation context through static task structure."""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import replace
from hashlib import sha256

from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind, SourceLocation


def execution_hosts(graph: CodeGraph) -> dict[str, set[str]]:
    """Find possible execution hosts from selected playbooks and static imports."""
    outgoing: dict[str, list[str]] = defaultdict(list)
    for edge in graph.edges:
        if edge.kind in {EdgeKind.CONTAINS, EdgeKind.INCLUDES} and edge.target_id in graph.nodes:
            outgoing[edge.source_id].append(edge.target_id)
    roots = [
        node.id
        for node in graph.nodes.values()
        if node.kind == NodeKind.MODULE
        and "/roles/" not in node.location.file_path
        and any(graph.nodes[target].kind == NodeKind.PLAY for target in outgoing[node.id])
    ]
    pending = deque((root, "unknown") for root in roots)
    seen: set[tuple[str, str]] = set()
    hosts: dict[str, set[str]] = defaultdict(set)
    while pending:
        node_id, inherited = pending.popleft()
        if (node_id, inherited) in seen:
            continue
        seen.add((node_id, inherited))
        node = graph.nodes[node_id]
        attrs = dict(node.attributes)
        host = attrs.get("hosts", inherited) if node.kind == NodeKind.PLAY else inherited
        if node.kind in {NodeKind.TASK, NodeKind.HANDLER}:
            host = attrs.get("delegate_to", host)
        host = "controller" if host == "localhost" else str(host)
        hosts[node_id].add(host)
        pending.extend((target, host) for target in outgoing[node_id])
    return hosts


def bind_artifact_hosts(graph: CodeGraph) -> None:
    """Bind target-host artifacts where static ancestry gives one host."""
    hosts = execution_hosts(graph)
    updated: list[CodeEdge] = []
    for edge in graph.edges:
        if edge.kind not in {EdgeKind.PRODUCES, EdgeKind.CONSUMED_BY, EdgeKind.REMOVES}:
            updated.append(edge)
            continue
        artifact_id = edge.source_id if edge.kind == EdgeKind.CONSUMED_BY else edge.target_id
        task_id = edge.target_id if edge.kind == EdgeKind.CONSUMED_BY else edge.source_id
        artifact = graph.nodes.get(artifact_id)
        if artifact is None or artifact.kind != NodeKind.ARTIFACT:
            updated.append(edge)
            continue
        if dict(artifact.attributes).get("host") != "target":
            updated.append(edge)
            continue
        known = hosts.get(task_id, set()) - {"unknown"}
        if len(known) != 1:
            updated.append(edge)
            continue
        host = next(iter(known))
        identity = f"{host}\0{artifact.name}"
        new_id = f"ansible:artifact:{sha256(identity.encode()).hexdigest()[:20]}"
        if new_id not in graph.nodes:
            graph.nodes[new_id] = replace(
                artifact,
                id=new_id,
                location=SourceLocation(f"<ansible-artifact:{host}>", 1, 1),
                attributes=tuple(
                    (key, host if key == "host" else value) for key, value in artifact.attributes
                ),
            )
        updated.append(
            replace(
                edge,
                source_id=new_id if edge.kind == EdgeKind.CONSUMED_BY else edge.source_id,
                target_id=new_id if edge.kind != EdgeKind.CONSUMED_BY else edge.target_id,
                confidence=EdgeConfidence.INFERRED
                if edge.confidence == EdgeConfidence.CERTAIN
                else edge.confidence,
            )
        )
    graph.edges = updated
    referenced = {node_id for edge in updated for node_id in (edge.source_id, edge.target_id)}
    for node_id, node in list(graph.nodes.items()):
        if node.kind == NodeKind.ARTIFACT and node_id not in referenced:
            del graph.nodes[node_id]
