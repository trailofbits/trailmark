"""Publish source evidence for contract conventions without inventing code or tags."""

from trailmark.models.entrypoints import EntrypointEvidence
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind, NodeOrigin


def record_contract_hooks(graph: CodeGraph) -> None:
    """Use the implementation or field ID after source selection and root renaming."""
    hooks = graph._parse_state.contract_hooks
    if not hooks:
        return
    for unit in graph.nodes.values():
        if unit.origin != NodeOrigin.SOURCE:
            continue
        for marker in hooks.get(unit.location, ()):
            if unit.kind != marker.kind:
                continue
            sui = marker.rule == "sui.init"
            # Constants, immutables and transient variables have a declaring
            # container but no persistent state node in the graph.
            container = unit.kind in {NodeKind.CONTRACT, NodeKind.LIBRARY}
            unresolved = ("move_dialect", "module_publication") if sui else ("getter_abi",)
            if "abi_coder" in dict(marker.details):
                unresolved = (*unresolved, "compiler_version")
            if container:
                unresolved = ("source_target_unavailable", *unresolved)
            graph.add_entrypoint_evidence(
                EntrypointEvidence(
                    None if container else unit.id,
                    "language" if sui else "declaration",
                    marker.rule,
                    marker.location,
                    source_id=unit.id if container else None,
                    symbol=marker.symbol,
                    binding="unresolved" if container else "resolved",
                    details=marker.details,
                    unresolved=(*unresolved, "runtime_activation"),
                )
            )
