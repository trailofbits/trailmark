"""Generate Mermaid diagrams from Trailmark code graphs."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import deque
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from trailmark.models.lookup import resolve_node_id

if TYPE_CHECKING:
    from trailmark.plugins import ParserSelection
    from trailmark.query.api import QueryEngine

_MAX_NODES = 100

_DIAGRAM_TYPES = (
    "call-graph",
    "class-hierarchy",
    "module-deps",
    "containment",
    "complexity",
    "data-flow",
    "provisioning",
)

_CONTAINER_KINDS = frozenset({"class", "struct", "interface", "trait", "enum"})

_MEMBER_KINDS = frozenset({"function", "method"})

_PROVISIONING_KINDS = frozenset({"produces", "consumed_by", "configures", "renders"})


def sanitize_id(node_id: str) -> str:
    """Convert a Trailmark node ID to a Mermaid-safe identifier."""
    safe = re.sub(r"[^a-zA-Z0-9_]", "_", node_id)
    if not safe:
        return "n_empty"
    if safe[0].isdigit():
        safe = f"n_{safe}"
    return safe


def _mermaid_ids(node_ids: Iterable[str]) -> dict[str, str]:
    """Allocate deterministic, distinct IDs, keeping unambiguous spellings."""
    groups: dict[str, list[str]] = {}
    for node_id in sorted(set(node_ids)):
        groups.setdefault(sanitize_id(node_id), []).append(node_id)
    used = set(groups)
    result: dict[str, str] = {}
    for base, originals in groups.items():
        if len(originals) == 1:
            result[originals[0]] = base
            continue
        for original in originals:
            suffix = hashlib.sha256(original.encode()).hexdigest()[:12]
            candidate = f"{base}__{suffix}"
            index = 1
            while candidate in used:
                candidate = f"{base}__{suffix}_{index}"
                index += 1
            used.add(candidate)
            result[original] = candidate
    return result


def node_label(node: dict[str, Any]) -> str:
    """Build a human-readable label for a graph node."""
    name = node.get("name", node.get("id", "?"))
    kind = node.get("kind", "")
    cc = node.get("cyclomatic_complexity")
    parts = [name]
    if kind:
        parts.append(kind)
    if cc is not None:
        parts.append(f"CC={cc}")
    return ", ".join(parts)


def mermaid_label(node: dict[str, Any]) -> str:
    """Build ``node_label`` escaped for a quoted Mermaid label (``id["..."]``).

    A raw ``"`` ends the quoted label early, and Mermaid then rejects the
    whole diagram. Unresolved-call proxies are named after the call text, so
    any call with a string argument (``rs.getString("id")``) triggers this.
    Mermaid renders the ``#quot;`` entity as ``"``.
    """
    return node_label(node).replace('"', "#quot;")


def edge_style(confidence: str) -> str:
    """Return a Mermaid arrow based on edge confidence."""
    if confidence == "inferred":
        return "-.->"
    if confidence == "uncertain":
        return "-..->"
    return "-->"


def complexity_class(cc: int | None) -> str:
    """Map cyclomatic complexity to a Mermaid style class name."""
    if cc is None or cc < 5:
        return "low"
    if cc <= 10:
        return "medium"
    return "high"


def build_engine(
    target: str,
    language: str,
    *,
    allow_empty: bool = False,
    strict: bool = False,
    parsers: ParserSelection | None = None,
) -> QueryEngine:
    """Construct a QueryEngine, exiting with guidance on failure."""
    try:
        from trailmark.query.api import QueryEngine
    except ImportError:
        print(
            "Error: trailmark is not installed.\nRun: uv pip install -e /path/to/trailmark",
            file=sys.stderr,
        )
        sys.exit(1)
    try:
        return QueryEngine.from_directory(
            target, language=language, allow_empty=allow_empty, strict=strict, parsers=parsers
        )
    except (ValueError, OSError) as exc:
        print(f"trailmark: error: {exc}", file=sys.stderr)
        sys.exit(2)


def _load_graph(engine: QueryEngine) -> dict[str, Any]:
    """Parse the engine's full JSON export into a dict."""
    return json.loads(engine.to_json())


def _suggest_focus(
    graph: dict[str, Any],
    limit: int = 20,
) -> str:
    """Return a comma-separated sample of available node names."""
    names = [n.get("name", nid) for nid, n in list(graph.get("nodes", {}).items())[:limit]]
    return ", ".join(names)


def _find_focus_node(
    graph: dict[str, Any],
    focus: str,
) -> str | None:
    """Resolve a focus name to a node ID, or None."""
    return resolve_node_id(
        graph.get("nodes", {}),
        focus,
        name_of=lambda node: node.get("name", ""),
        is_proxy=lambda node: node.get("kind") == "proxy" or node.get("origin") == "proxy",
        is_specification=lambda node: node.get("kind") == "specification",
    )


def _require_focus_node(
    graph: dict[str, Any],
    focus: str,
) -> str:
    """Resolve a focus name or exit with a helpful message."""
    nid = _find_focus_node(graph, focus)
    if nid is not None:
        return nid
    print(
        f"Error: node '{focus}' not found.\nAvailable: {_suggest_focus(graph)}",
        file=sys.stderr,
    )
    raise SystemExit(1)


# ── BFS neighbor collection ─────────────────────────────────────


def collect_neighbors(
    engine: QueryEngine,
    focus_name: str,
    depth: int,
) -> tuple[dict[str, dict[str, Any]], list[tuple[str, str, str]]]:
    """BFS from focus node collecting nodes and call edges."""
    graph = _load_graph(engine)
    focus_id = _require_focus_node(graph, focus_name)

    nodes_map = graph.get("nodes", {})
    edges_list = graph.get("edges", [])
    call_fwd: dict[str, list[tuple[str, str]]] = {}
    call_rev: dict[str, list[tuple[str, str]]] = {}
    for e in edges_list:
        if e.get("kind") != "calls":
            continue
        src, tgt = e["source"], e["target"]
        conf = e.get("confidence", "certain")
        call_fwd.setdefault(src, []).append((tgt, conf))
        call_rev.setdefault(tgt, []).append((src, conf))

    collected: dict[str, dict[str, Any]] = {}
    collected_edges: list[tuple[str, str, str]] = []
    queue: deque[tuple[str, int]] = deque([(focus_id, 0)])
    visited: set[str] = {focus_id}

    while queue:
        nid, d = queue.popleft()
        if nid in nodes_map:
            collected[nid] = nodes_map[nid]
        if d >= depth:
            continue
        for tgt, conf in call_fwd.get(nid, []):
            collected_edges.append((nid, tgt, conf))
            if tgt not in visited:
                visited.add(tgt)
                queue.append((tgt, d + 1))
        for src, conf in call_rev.get(nid, []):
            collected_edges.append((src, nid, conf))
            if src not in visited:
                visited.add(src)
                queue.append((src, d + 1))

    return collected, collected_edges


# ── Emitters ─────────────────────────────────────────────────────


def emit_call_graph(
    engine: QueryEngine,
    focus: str | None,
    depth: int,
    direction: str,
) -> str:
    """Emit a Mermaid flowchart of call relationships."""
    if focus:
        nodes, edges = collect_neighbors(engine, focus, depth)
    else:
        graph = _load_graph(engine)
        nodes = graph.get("nodes", {})
        edges = [
            (e["source"], e["target"], e.get("confidence", "certain"))
            for e in graph.get("edges", [])
            if e.get("kind") == "calls"
        ]
        _warn_if_large(nodes)

    return _render_flowchart(nodes, edges, direction)


def emit_class_hierarchy(
    engine: QueryEngine,
    direction: str,
) -> str:
    """Emit a Mermaid classDiagram of inheritance relationships."""
    graph = _load_graph(engine)
    nodes = graph.get("nodes", {})
    ids = _mermaid_ids(set(nodes))
    edges = graph.get("edges", [])

    type_nodes = {nid: n for nid, n in nodes.items() if n.get("kind") in _CONTAINER_KINDS}
    if not type_nodes:
        return _empty_diagram("classDiagram", "No classes found")

    _warn_if_large(type_nodes)
    lines = ["classDiagram", f"    direction {direction}"]
    for nid, n in type_nodes.items():
        lines.append(f"    class {ids[nid]} {{\n        {n.get('kind', '')}\n    }}")

    for e in edges:
        src, tgt = e.get("source"), e.get("target")
        kind = e.get("kind")
        if kind == "inherits" and src in type_nodes and tgt in type_nodes:
            lines.append(f"    {ids[tgt]} <|-- {ids[src]}")
        elif kind == "implements" and src in type_nodes and tgt in type_nodes:
            lines.append(f"    {ids[tgt]} <|.. {ids[src]}")

    return "\n".join(lines)


def emit_module_deps(
    engine: QueryEngine,
    direction: str,
) -> str:
    """Emit a Mermaid flowchart of module import relationships."""
    graph = _load_graph(engine)
    nodes = graph.get("nodes", {})
    import_edges = [
        (e["source"], e["target"], e.get("confidence", "certain"))
        for e in graph.get("edges", [])
        if e.get("kind") == "imports"
    ]
    if not import_edges:
        return _empty_diagram(f"flowchart {direction}", "No import edges found")

    involved = set()
    for src, tgt, _ in import_edges:
        involved.add(src)
        involved.add(tgt)
    mod_nodes = {nid: n for nid, n in nodes.items() if nid in involved}
    _warn_if_large(mod_nodes)
    return _render_flowchart(mod_nodes, import_edges, direction)


def emit_containment(
    engine: QueryEngine,
    direction: str,
) -> str:
    """Emit a Mermaid classDiagram showing class members."""
    graph = _load_graph(engine)
    nodes = graph.get("nodes", {})
    ids = _mermaid_ids(set(nodes))
    edges = graph.get("edges", [])

    containers: dict[str, list[str]] = {}
    for e in edges:
        if e.get("kind") != "contains":
            continue
        parent, child = e["source"], e["target"]
        parent_node = nodes.get(parent, {})
        child_node = nodes.get(child, {})
        if parent_node.get("kind") in _CONTAINER_KINDS and child_node.get("kind") in _MEMBER_KINDS:
            containers.setdefault(parent, []).append(child)

    if not containers:
        return _empty_diagram("classDiagram", "No containment found")

    _warn_if_large({parent: nodes[parent] for parent in containers})
    lines = ["classDiagram", f"    direction {direction}"]
    for parent_id, children in containers.items():
        parent = nodes[parent_id]
        sid = ids[parent_id]
        lines.append(f"    class {sid} {{")
        for child_id in children:
            child = nodes.get(child_id, {})
            cname = child.get("name", child_id)
            ret = ""
            if child.get("return_type"):
                rt = child["return_type"]
                ret = f" {rt.get('name', '')}" if isinstance(rt, dict) else f" {rt}"
            lines.append(f"        +{cname}(){ret}")
        lines.append("    }")

    return "\n".join(lines)


def emit_complexity(
    engine: QueryEngine,
    threshold: int,
    direction: str,
) -> str:
    """Emit a flowchart with nodes color-coded by complexity."""
    graph = _load_graph(engine)
    nodes = graph.get("nodes", {})
    ids = _mermaid_ids(set(nodes))
    edges = graph.get("edges", [])

    cc_nodes = {
        nid: n for nid, n in nodes.items() if (n.get("cyclomatic_complexity") or 0) >= threshold
    }
    if not cc_nodes:
        return _empty_diagram(
            f"flowchart {direction}",
            f"No nodes with CC >= {threshold}",
        )

    cc_ids = set(cc_nodes)
    call_edges = [
        (e["source"], e["target"], e.get("confidence", "certain"))
        for e in edges
        if e.get("kind") == "calls" and e["source"] in cc_ids and e["target"] in cc_ids
    ]

    _warn_if_large(cc_nodes)
    lines = [f"flowchart {direction}"]
    for nid, n in cc_nodes.items():
        sid = ids[nid]
        label = mermaid_label(n)
        cls = complexity_class(n.get("cyclomatic_complexity"))
        lines.append(f'    {sid}["{label}"]:::{cls}')

    for src, tgt, conf in call_edges:
        lines.append(f"    {ids[src]} {edge_style(conf)} {ids[tgt]}")

    lines.append("    classDef low fill:rgba(40,167,69,0.2),stroke:#28a745,color:#28a745")
    lines.append("    classDef medium fill:rgba(255,193,7,0.2),stroke:#e6a817,color:#e6a817")
    lines.append("    classDef high fill:rgba(220,53,69,0.2),stroke:#dc3545,color:#dc3545")

    return "\n".join(lines)


def emit_data_flow(
    engine: QueryEngine,
    focus: str | None,
    depth: int,
    direction: str,
) -> str:
    """Show entrypoint paths of at most ``depth`` edges with actual confidence.

    When parallel call sites disagree, show the weakest confidence.
    """
    if depth < 1:
        msg = "depth must be at least 1 (measured in edges)"
        raise ValueError(msg)
    surface = engine.attack_surface()
    if not surface:
        return _empty_diagram(
            f"flowchart {direction}",
            "No entrypoints found",
        )

    graph = _load_graph(engine)
    nodes = graph.get("nodes", {})
    ids = _mermaid_ids(set(nodes))
    ep_ids = {ep["node_id"] for ep in surface}

    all_path_nodes: dict[str, dict[str, Any]] = {}
    all_path_edges: list[tuple[str, str, str]] = []
    confidence_by_pair = _call_confidences(graph)

    targets = _resolve_data_flow_targets(engine, graph, focus, ep_ids)

    for ep_id in sorted(ep_ids):
        for tgt_id in targets:
            paths = engine.paths_between(ep_id, tgt_id, max_depth=depth)
            for path in paths:
                _collect_path(path, nodes, confidence_by_pair, all_path_nodes, all_path_edges)

    if not all_path_nodes:
        return _empty_diagram(
            f"flowchart {direction}",
            "No paths from entrypoints to targets",
        )

    _warn_if_large(all_path_nodes)
    lines = [f"flowchart {direction}"]
    for nid, n in all_path_nodes.items():
        sid = ids[nid]
        label = mermaid_label(n)
        if nid in ep_ids:
            lines.append(f'    {sid}(["{label}"]):::entrypoint')
        else:
            lines.append(f'    {sid}["{label}"]')

    seen_edges: set[tuple[str, str]] = set()
    for src, tgt, conf in all_path_edges:
        key = (src, tgt)
        if key not in seen_edges:
            seen_edges.add(key)
            lines.append(f"    {ids[src]} {edge_style(conf)} {ids[tgt]}")

    lines.append("    classDef entrypoint fill:rgba(0,123,255,0.2),stroke:#007bff,color:#007bff")

    return "\n".join(lines)


def emit_provisioning(
    engine: QueryEngine, source: str | None, target: str | None, depth: int, direction: str
) -> str:
    """Show Ansible artifact edges, optionally scoped to endpoints."""
    if depth < 1:
        raise ValueError("provisioning depth must be at least 1")
    graph = _load_graph(engine)
    nodes = graph.get("nodes", {})
    endpoints: list[str | None] = []
    for reference in (source, target):
        resolved = _find_focus_node(graph, reference) if reference else None
        if reference and resolved is None:
            raise ValueError(f"provisioning node '{reference}' not found")
        endpoints.append(resolved)
    source_id, target_id = endpoints
    edges = _provisioning_edges(engine, graph, source_id, target_id, depth)
    if not edges:
        message = (
            "No provisioning path found" if source and target else "No provisioning edges found"
        )
        return _empty_diagram(f"flowchart {direction}", message)
    involved = {node_id for edge in edges for node_id in (edge["source"], edge["target"])}
    ids = _mermaid_ids(involved)
    _warn_if_large({node_id: nodes[node_id] for node_id in involved})
    lines = [f"flowchart {direction}"]
    for node_id in sorted(involved):
        node = nodes[node_id]
        label = mermaid_label(node)
        host = node.get("attributes", {}).get("host")
        if host:
            label += f" @ {host}".replace('"', "#quot;")
        lines.append(f'    {ids[node_id]}["{label}"]')
    rendered: set[tuple[str, str, str, str, str]] = set()
    for edge in edges:
        location = edge.get("location") or {}
        file_path = location.get("file_path", "")
        line = location.get("start_line", "")
        evidence = f" {file_path}:{line}" if file_path else ""
        label = f"{edge['kind']}{evidence}".replace('"', "#quot;").replace("|", "#pipe;")
        item = (
            edge["source"],
            edge["target"],
            label,
            edge.get("confidence", "certain"),
            edge["kind"],
        )
        if item in rendered:
            continue
        rendered.add(item)
        arrow = edge_style(item[3])
        lines.append(f"    {ids[item[0]]} {arrow}|{label}| {ids[item[1]]}")
    return "\n".join(lines)


def _provisioning_edges(
    engine: QueryEngine,
    graph: dict[str, Any],
    source: str | None,
    target: str | None,
    depth: int,
) -> list[dict[str, Any]]:
    if source and target:
        paths = engine.provisioning_paths_between(source, target, max_depth=depth)
        return [edge for path in paths for step in path["steps"] for edge in step["edges"]]
    edges = [edge for edge in graph.get("edges", []) if edge.get("kind") in _PROVISIONING_KINDS]
    if source is None and target is None:
        return edges
    focus = source if source is not None else target
    forward = source is not None
    visited = {focus}
    selected: list[dict[str, Any]] = []
    frontier = {focus}
    for _ in range(depth):
        matches = [
            edge for edge in edges if (edge["source"] if forward else edge["target"]) in frontier
        ]
        selected.extend(matches)
        adjacent = {edge["target"] if forward else edge["source"] for edge in matches}
        frontier = adjacent - visited
        if not frontier:
            break
        visited.update(frontier)
    return selected


def _resolve_data_flow_targets(
    engine: QueryEngine,
    graph: dict[str, Any],
    focus: str | None,
    ep_ids: set[str],
) -> list[str]:
    """Determine target node IDs for data-flow diagrams."""
    if focus:
        return [_require_focus_node(graph, focus)]
    hotspots = engine.complexity_hotspots(threshold=10)
    return [h["id"] for h in hotspots if h["id"] not in ep_ids][:10]


def _call_confidences(graph: dict[str, Any]) -> dict[tuple[str, str], str]:
    """Choose the weakest confidence among parallel CALLS sites per adjacency."""
    ranks = {"certain": 0, "inferred": 1, "uncertain": 2}
    result: dict[tuple[str, str], str] = {}
    for edge in graph.get("edges", []):
        if edge.get("kind") != "calls":
            continue
        pair = (edge["source"], edge["target"])
        confidence = edge["confidence"]
        if pair not in result or ranks[confidence] > ranks[result[pair]]:
            result[pair] = confidence
    return result


def _collect_path(
    path: list[str],
    nodes: dict[str, dict[str, Any]],
    confidence_by_pair: dict[tuple[str, str], str],
    out_nodes: dict[str, dict[str, Any]],
    out_edges: list[tuple[str, str, str]],
) -> None:
    """Add nodes and edges from a single path to collectors."""
    for nid in path:
        if nid not in out_nodes and nid in nodes:
            out_nodes[nid] = nodes[nid]
    for i in range(len(path) - 1):
        source, target = path[i], path[i + 1]
        out_edges.append((source, target, confidence_by_pair[(source, target)]))


# ── Shared rendering helpers ─────────────────────────────────────


def _render_flowchart(
    nodes: dict[str, dict[str, Any]],
    edges: list[tuple[str, str, str]],
    direction: str,
) -> str:
    """Render a generic Mermaid flowchart from nodes and edges."""
    ids = _mermaid_ids(set(nodes) | {endpoint for src, tgt, _ in edges for endpoint in (src, tgt)})
    lines = [f"flowchart {direction}"]
    for nid, n in nodes.items():
        sid = ids[nid]
        label = mermaid_label(n)
        lines.append(f'    {sid}["{label}"]')
    for src, tgt, conf in edges:
        lines.append(f"    {ids[src]} {edge_style(conf)} {ids[tgt]}")
    return "\n".join(lines)


def _empty_diagram(header: str, message: str) -> str:
    """Return a minimal diagram with a note about missing data."""
    sid = sanitize_id(message.replace(" ", "_"))
    return f"{header}\n    {sid}[{message}]"


def _warn_if_large(nodes: dict[str, Any]) -> None:
    """Print a warning if the node set exceeds the cap."""
    if len(nodes) > _MAX_NODES:
        print(
            f"Warning: {len(nodes)} nodes exceeds {_MAX_NODES}. "
            "Consider analyzing a smaller target.",
            file=sys.stderr,
        )


# ── CLI entry point ──────────────────────────────────────────────


def add_diagram_arguments(parser: argparse.ArgumentParser) -> None:
    """Register the diagram CLI options on a parser or subparser.

    Shared by the standalone ``trailmark.diagram`` entry point and the
    ``trailmark diagram`` subcommand. The main CLI adds parser-backend
    options separately; the standalone command uses built-in parsers.
    """
    parser.add_argument("--target", "-t", required=True, help="Directory to analyze")
    parser.add_argument(
        "--language",
        "-l",
        default="auto",
        help="Source language (default: auto)",
    )
    parser.add_argument(
        "--strict", action="store_true", help="Reject source analysis with parse diagnostics"
    )
    parser.add_argument(
        "--allow-empty",
        action="store_true",
        help="Allow an existing directory with zero matching source files",
    )
    parser.add_argument(
        "--type",
        "-T",
        required=True,
        choices=_DIAGRAM_TYPES,
        dest="diagram_type",
        help="Diagram type",
    )
    parser.add_argument("--focus", "-f", default=None, help="Focus node name")
    parser.add_argument("--from", dest="source", help="Provisioning path source node")
    parser.add_argument("--to", dest="target_node", help="Provisioning path target node")
    parser.add_argument(
        "--depth",
        "-d",
        type=int,
        default=None,
        help="Maximum edge depth (default: 2 for call-graph, 20 for data-flow and provisioning)",
    )
    parser.add_argument(
        "--direction",
        default="TB",
        choices=("TB", "LR"),
        help="Layout direction",
    )
    parser.add_argument(
        "--threshold",
        type=int,
        default=10,
        help="Complexity threshold",
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments."""
    p = argparse.ArgumentParser(description="Generate Mermaid diagrams from Trailmark graphs.")
    add_diagram_arguments(p)
    return p.parse_args(argv)


def render_diagram(engine: QueryEngine, args: argparse.Namespace) -> str:
    """Dispatch to the emitter for ``args.diagram_type`` and return Mermaid text.

    ``args.diagram_type`` is constrained to ``_DIAGRAM_TYPES`` by argparse, so
    the final branch handles ``containment`` without a fallback path.
    """
    depth = args.depth
    if depth is None:
        depth = 20 if args.diagram_type in {"data-flow", "provisioning"} else 2
    if args.diagram_type == "provisioning":
        if args.focus:
            raise ValueError("--focus cannot be combined with --type provisioning")
        return emit_provisioning(engine, args.source, args.target_node, depth, args.direction)
    if args.source or args.target_node:
        raise ValueError("--from and --to require --type provisioning")
    if args.diagram_type == "call-graph":
        return emit_call_graph(engine, args.focus, depth, args.direction)
    if args.diagram_type == "complexity":
        return emit_complexity(engine, args.threshold, args.direction)
    if args.diagram_type == "data-flow":
        return emit_data_flow(engine, args.focus, depth, args.direction)
    if args.diagram_type == "class-hierarchy":
        return emit_class_hierarchy(engine, args.direction)
    if args.diagram_type == "module-deps":
        return emit_module_deps(engine, args.direction)
    return emit_containment(engine, args.direction)


def main(argv: list[str] | None = None) -> int:
    """Entry point: parse args, build graph, emit diagram."""
    args = parse_args(argv)
    engine = build_engine(
        args.target, args.language, allow_empty=args.allow_empty, strict=args.strict
    )
    print(render_diagram(engine, args))
    return 0


if __name__ == "__main__":
    sys.exit(main())
