"""High-level query API for Trailmark code graphs."""

from __future__ import annotations

import json
from dataclasses import asdict
from typing import Any, cast

import trailmark.parse as _parse_api
from trailmark import __version__
from trailmark._progress import report_progress
from trailmark.analysis.augment import augment_from_sarif, augment_from_weaudit
from trailmark.analysis.binary import augment_from_binary_graph
from trailmark.analysis.diff import compute_diff
from trailmark.analysis.entrypoint_candidates import discover_entrypoint_candidates
from trailmark.analysis.entrypoints import detect_entrypoints
from trailmark.analysis.native_binary import augment_binary_file, disassemble_binary
from trailmark.analysis.preanalysis import run_preanalysis
from trailmark.analysis.proxies import ensure_proxy_nodes, unit_type_refs
from trailmark.models.annotations import Annotation, AnnotationKind
from trailmark.models.binary import BinaryImportOptions
from trailmark.models.call_structure import CallGroup
from trailmark.models.constraints import (
    ConstraintClaim,
    ConstraintEntailment,
    ConstraintEvidence,
    ConstraintExpr,
    ConstraintRequirement,
    PreconditionCheck,
)
from trailmark.models.edges import CodeEdge, EdgeKind
from trailmark.models.entrypoints import EntrypointEvidence
from trailmark.models.exceptions import ExceptionEvent
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, NodeOrigin, TypeParameter, TypeRef
from trailmark.plugins import ParserSelection
from trailmark.source_policy import SourcePolicy
from trailmark.storage.graph_store import GraphStore


def detect_languages(path: str) -> list[str]:
    """Detect languages under ``path``.

    Deprecated: import from ``trailmark.parse`` instead.
    """
    return _parse_api.detect_languages(path)


class QueryEngine:
    """Facade for building and querying code graphs."""

    def __init__(self, store: GraphStore) -> None:
        self._store = store

    @classmethod
    def from_directory(
        cls,
        path: str,
        language: str = "python",
        *,
        detect_entrypoints_: bool = True,
        allow_empty: bool = False,
        strict: bool = False,
        source_policy: SourcePolicy | None = None,
        parsers: ParserSelection | None = None,
    ) -> QueryEngine:
        """Parse a directory and return a ready-to-query engine.

        ``language`` accepts a specific language name (e.g. ``"python"``,
        ``"rust"``, ``"solidity"``), ``"auto"`` to detect and merge every
        language with at least one matching file under ``path``, or a
        comma-separated list like ``"python,rust"`` for an explicit set.

        Missing/non-directory roots and zero inspected source files raise
        ``ValueError``. Set ``allow_empty=True`` for an intentional empty
        input. ``summary()`` reports selected languages and source-file counts.
        ``strict=True`` raises ``ValueError`` for parse or unsupported-syntax
        diagnostics in any selected file.
        ``parsers`` explicitly selects optional backends per language; built-in
        parsers remain the default. See ``trailmark.plugins.ParserConfig``.

        Entrypoint detection runs automatically so that ``attack_surface()``
        and the entrypoint-dependent preanalysis passes have data to work
        with. Pass ``detect_entrypoints_=False`` to skip it (e.g. when the
        caller wants to drive detection separately).
        """
        graph = _parse_api.parse_directory(
            path,
            language=language,
            allow_empty=allow_empty,
            strict=strict,
            source_policy=source_policy,
            parsers=parsers,
        )
        if detect_entrypoints_:
            report_progress("Detecting entrypoints")
            graph.entrypoints.update(detect_entrypoints(graph, path))
            report_progress("Discovering entrypoint candidates")
            discover_entrypoint_candidates(graph)
        report_progress("Indexing graph")
        store = GraphStore(graph)
        return cls(store)

    @classmethod
    def from_graph(cls, graph: CodeGraph) -> QueryEngine:
        """Create an engine retaining the supplied mutable graph.

        Proxy normalization updates ``graph`` in place. Complete direct node
        and edge edits before construction, then use the engine's mutation
        APIs so its topology indexes stay synchronized.
        """
        store = GraphStore(ensure_proxy_nodes(graph))
        return cls(store)

    @classmethod
    def from_snapshot(
        cls,
        snapshot: str | dict[str, object],
        *,
        verify_sources: bool = False,
    ) -> QueryEngine:
        """Restore a complete analysis snapshot without importing or reparsing source."""
        if isinstance(snapshot, str):
            try:
                snapshot = json.loads(snapshot)
            except (ValueError, RecursionError) as error:
                raise ValueError("Invalid analysis snapshot JSON") from error
        return cls(GraphStore.from_snapshot(snapshot, verify_sources=verify_sources))

    def to_snapshot(
        self,
        *,
        source_revision: str | None = None,
        tool_revision: str | None = None,
        indent: int | None = 2,
    ) -> str:
        """Serialize complete analysis state with version and source provenance."""
        return json.dumps(
            self._store.to_snapshot(source_revision=source_revision, tool_revision=tool_revision),
            indent=indent,
        )

    def diff_against(self, other: QueryEngine) -> dict[str, Any]:
        """Return a structured diff of ``self`` relative to ``other``.

        ``other`` is treated as the "before" state, ``self`` as "after".
        See ``trailmark.analysis.diff.compute_diff`` for the returned
        schema.
        """
        return compute_diff(other._store._graph, self._store._graph)  # noqa: SLF001

    def callers_of(self, name: str) -> list[dict[str, Any]]:
        """Find all callers of a function/method by name."""
        node_id = self._store.find_node_id(name)
        if node_id is None:
            return []
        return [_unit_to_dict(u) for u in self._store.callers_of(node_id)]

    def callees_of(self, name: str) -> list[dict[str, Any]]:
        """Find all functions/methods called by the named unit."""
        node_id = self._store.find_node_id(name)
        if node_id is None:
            return []
        return [_unit_to_dict(u) for u in self._store.callees_of(node_id)]

    def state_read_by(self, name: str) -> list[dict[str, Any]]:
        """Find persistent state directly read by the named unit."""
        node_id = self._store.find_node_id(name)
        if node_id is None:
            return []
        return [_unit_to_dict(u) for u in self._store.state_read_by(node_id)]

    def state_written_by(self, name: str) -> list[dict[str, Any]]:
        """Find persistent state directly written by the named unit."""
        node_id = self._store.find_node_id(name)
        if node_id is None:
            return []
        return [_unit_to_dict(u) for u in self._store.state_written_by(node_id)]

    def readers_of(self, name: str) -> list[dict[str, Any]]:
        """Find units that directly read the named state node."""
        node_id = self._store.find_node_id(name)
        if node_id is None:
            return []
        return [_unit_to_dict(u) for u in self._store.readers_of(node_id)]

    def writers_of(self, name: str) -> list[dict[str, Any]]:
        """Find units that directly write the named state node."""
        node_id = self._store.find_node_id(name)
        if node_id is None:
            return []
        return [_unit_to_dict(u) for u in self._store.writers_of(node_id)]

    def ancestors_of(
        self, name: str, *, edge_kinds: tuple[str | EdgeKind, ...] = ("calls",)
    ) -> list[dict[str, Any]]:
        """Find nodes that transitively reach ``name`` through the selected edges.

        By default this follows calls, providing an upward slice for a sink.
        """
        kinds = _coerce_edge_kinds(edge_kinds)
        node_id = self._store.find_node_id(name)
        if node_id is None:
            return []
        ancestor_ids = self._store.ancestors_of(node_id, edge_kinds=kinds)
        result: list[dict[str, Any]] = []
        for aid in sorted(ancestor_ids):
            unit = self._store._graph.nodes.get(aid)  # noqa: SLF001
            if unit is not None:
                result.append(_unit_to_dict(unit))
        return result

    def reachable_from(
        self, name: str, *, edge_kinds: tuple[str | EdgeKind, ...] = ("calls",)
    ) -> list[dict[str, Any]]:
        """Find nodes transitively reachable through the selected edge kinds.

        Defaults to the transitive closure of ``callees_of``.
        """
        kinds = _coerce_edge_kinds(edge_kinds)
        node_id = self._store.find_node_id(name)
        if node_id is None:
            return []
        reachable_ids = self._store.reachable_from(node_id, edge_kinds=kinds)
        result: list[dict[str, Any]] = []
        for rid in sorted(reachable_ids):
            unit = self._store._graph.nodes.get(rid)  # noqa: SLF001
            if unit is not None:
                result.append(_unit_to_dict(unit))
        return result

    def paths_between(
        self,
        src: str,
        dst: str,
        *,
        max_depth: int = 20,
        edge_kinds: tuple[str | EdgeKind, ...] = ("calls",),
    ) -> list[list[str]]:
        """Find nontrivial paths of at most ``max_depth`` edges (positive).

        Traverses calls by default; ``edge_kinds`` selects other relationships.
        """
        kinds = _coerce_edge_kinds(edge_kinds)
        src_id = self._store.find_node_id(src)
        dst_id = self._store.find_node_id(dst)
        return self._store.paths_between(
            src_id if src_id is not None else src,
            dst_id if dst_id is not None else dst,
            max_depth=max_depth,
            edge_kinds=kinds,
        )

    def connect_subgraphs(
        self,
        source: str,
        target: str,
        *,
        max_depth: int = 20,
        edge_kinds: tuple[str | EdgeKind, ...] = ("calls",),
    ) -> list[list[str]]:
        """Connect named subgraphs with at most ``max_depth`` edges (positive)."""
        kinds = _coerce_edge_kinds(edge_kinds)
        return self._store.connect_subgraphs(
            source,
            target,
            max_depth=max_depth,
            edge_kinds=kinds,
        )

    def entrypoint_paths_to(
        self,
        name: str,
        max_depth: int = 20,
    ) -> list[list[str]]:
        """Find call paths from any entrypoint to ``name``.

        Answers the canonical attack-surface question: "given this sink,
        what concrete entrypoint paths can reach it?" Returns a list of
        nontrivial ID paths bounded by ``max_depth`` edges (positive).
        """
        node_id = self._store.find_node_id(name)
        return self._store.entrypoint_paths_to(
            node_id if node_id is not None else name, max_depth=max_depth
        )

    def nodes_with_annotation(
        self,
        kind: AnnotationKind,
    ) -> list[dict[str, Any]]:
        """Return every node tagged with the given annotation kind."""
        return [_unit_to_dict(u) for u in self._store.nodes_with_annotation(kind)]

    def functions_that_raise(
        self,
        exception_name: str,
    ) -> list[dict[str, Any]]:
        """Return functions/methods whose parser-detected exception list
        includes the named exception.

        Looks at the legacy ``exception_types`` field; schema frontends such as
        Thrift also use it for declarations. Match is by type name
        (``TypeRef.name``) — modules/generics are ignored. Use exception event
        kinds to distinguish throws, handlers and declarations.
        """
        result: list[dict[str, Any]] = []
        for unit in self._store._graph.nodes.values():  # noqa: SLF001
            for exc in unit.exception_types:
                if exc.name == exception_name:
                    result.append(_unit_to_dict(unit))
                    break
        return result

    def exception_events(self, name: str) -> list[dict[str, Any]]:
        """Return throws, handlers and cleanup syntax owned by a resolved node.

        These events describe syntax, not runtime handler matching, propagation,
        cleanup guarantees, or a complete list of operations that may fail.
        """
        node_id = self._store.find_node_id(name)
        if node_id is None:
            return []
        return [_exception_event_to_dict(event) for event in self._store.exception_events(node_id)]

    def exception_support(self) -> list[dict[str, Any]]:
        """Describe inspected frontends' partial, unsupported and inapplicable capabilities."""
        return [asdict(support) for support in self._store.exception_support()]

    def attack_surface(self) -> list[dict[str, Any]]:
        """List all entrypoints with their trust levels."""
        result: list[dict[str, Any]] = []
        for node_id, tag in self._store.all_entrypoints():
            item: dict[str, Any] = {
                "node_id": node_id,
                "trust_level": tag.trust_level.value,
                "kind": tag.kind.value,
                "asset_value": tag.asset_value.value,
                "description": tag.description,
            }
            unit = self._store.unit(node_id)
            if unit is not None and unit.attributes:
                item["attributes"] = dict(unit.attributes)
            result.append(item)
        return result

    def call_metrics(self) -> list[dict[str, Any]]:
        """Rank source functions and methods by complexity with distinct call counts."""
        return [asdict(row) for row in self._store.call_structure().functions]

    def recursive_groups(self) -> list[dict[str, Any]]:
        """Return mutually recursive functions and the calls within each group."""
        return [_group_to_dict(group) for group in self._store.call_structure().recursive_groups]

    def module_cycles(self) -> list[dict[str, Any]]:
        """Return cyclic groups of modules with their cross-module function calls."""
        return [_group_to_dict(group) for group in self._store.call_structure().module_cycles]

    def call_structure(self) -> dict[str, Any]:
        """Report resolved source calls, function metrics and both kinds of cycles."""
        return {
            "resolved_call_pairs": self._store.call_structure().resolved_call_pairs,
            "functions": self.call_metrics(),
            "recursive_groups": self.recursive_groups(),
            "module_cycles": self.module_cycles(),
        }

    def complexity_hotspots(
        self,
        threshold: int = 10,
    ) -> list[dict[str, Any]]:
        """Find functions with high cyclomatic complexity."""
        nodes = self._store.nodes_by_complexity(threshold)
        return [_unit_to_dict(u) for u in _sort_by_complexity(nodes)]

    def annotate(
        self,
        name: str,
        kind: AnnotationKind,
        description: str,
        source: str = "manual",
    ) -> bool:
        """Add an annotation to a node by name.

        Returns False if the node is not found.
        """
        node_id = self._store.find_node_id(name)
        if node_id is None:
            return False
        annotation = Annotation(
            kind=kind,
            description=description,
            source=source,
        )
        return self._store.add_annotation(node_id, annotation)

    def call_sites(self, name: str) -> list[dict[str, Any]]:
        """Return owned source calls with operand syntax, current bindings, and explicit gaps."""
        node_id = self._store.find_node_id(name)
        if node_id is None:
            return []
        return [
            {
                "id": site.id,
                **asdict(site),
                "bindings": [_call_binding(edge) for edge in self._store.call_site_edges(site.id)],
            }
            for site in self._store.call_sites(node_id)
        ]

    def error_trace(self, name: str, *, max_depth: int = 8, max_paths: int = 100) -> dict[str, Any]:
        """Follow explicit failures through bounded, occurrence-specific caller paths."""
        from trailmark.analysis.error_trace import validate_limits
        from trailmark.models.snapshot import _encode

        node_id = self._store.find_node_id(name)
        if node_id is None:
            validate_limits(max_depth, max_paths)
            return {}
        trace = self._store.error_trace(node_id, max_depth=max_depth, max_paths=max_paths)
        return cast(dict[str, Any], _encode(trace)) if trace is not None else {}

    def caller_inventory(self, name: str) -> dict[str, Any]:
        """Inspect caller evidence and unresolved candidates without claiming completeness."""
        from trailmark.models.snapshot import _encode

        node_id = self._store.find_node_id(name)
        if node_id is None:
            return {}
        inventory = self._store.caller_inventory(node_id)
        return cast(dict[str, Any], _encode(inventory)) if inventory is not None else {}

    def constraint_support(self) -> list[dict[str, Any]]:
        """Return every registered frontend profile and any unverified imported languages."""
        return [asdict(profile) for profile in self._store.constraint_support()]

    def annotate_constraint(
        self,
        name: str,
        call_site_id: str,
        predicate: ConstraintExpr,
        *,
        semantics: str,
        evidence: tuple[ConstraintEvidence, ...],
        assumptions: tuple[str, ...] = (),
        source: str = "manual",
        reviewed: bool = False,
        description: str = "Call-site input constraint",
    ) -> bool:
        """Save an operand claim; validation checks provenance rather than semantic truth."""
        node_id = self._store.find_node_id(name)
        if node_id is None:
            return False
        if type(reviewed) is not bool:
            raise ValueError("Reviewed must be a Boolean attestation")
        claim = ConstraintClaim(
            call_site_id,
            predicate,
            self._store.constraint_dependencies(call_site_id),
            semantics,
            evidence,
            assumptions,
            "reviewed" if reviewed else "asserted",
        )
        return self._store.add_annotation(
            node_id, Annotation(AnnotationKind.CONSTRAINT, description, source, claim)
        )

    def constraints_of(self, name: str) -> list[dict[str, Any]]:
        """Return claims with snapshot-relative freshness, including stale claims."""
        from trailmark.query.constraint_render import render_constraint

        node_id = self._store.find_node_id(name)
        if node_id is None:
            return []
        return [
            {
                **_annotation_to_dict(annotation),
                "active": not reasons,
                "stale_reasons": reasons,
                "rendered": render_constraint(annotation.constraint.predicate),
            }
            for annotation, reasons in self._store.constraint_states(node_id)
            if annotation.constraint is not None
        ]

    def constraint_summary(
        self, name: str, parameter: int, *, assumptions: tuple[str, ...] = (), max_depth: int = 8
    ) -> dict[str, Any]:
        """Summarize one callee parameter conditionally; no closed-world default is assumed."""
        from trailmark.query.constraint_render import render_constraint

        node_id = self._store.find_node_id(name)
        if node_id is None:
            return {}
        result = self._store.constraint_summary(
            node_id, parameter, assumptions=assumptions, max_depth=max_depth
        )
        return (
            {**asdict(result), "rendered": render_constraint(result.predicate)}
            if result is not None
            else {}
        )

    def export_claims(self) -> dict[str, Any]:
        """Export portable grammar-versioned claims without a Trailmark version pin."""
        from trailmark.analysis.constraint_claims import claims_to_dict

        return claims_to_dict(self._store.export_claims())

    def import_claims(self, records: object) -> dict[str, Any]:
        """Import asserted claims; report duplicates, stale records and inactive candidates."""
        from trailmark.analysis.constraint_claims import claims_to_dict, read_claims

        return claims_to_dict(self._store.import_claims(read_claims(records)))

    def constraint_entails(
        self,
        name: str,
        parameter: int,
        predicate: ConstraintExpr,
        *,
        assumptions: tuple[str, ...] = (),
        max_depth: int = 8,
    ) -> dict[str, Any]:
        """Compare a parameter policy with conditional incoming evidence and each route."""
        node_id = self._store.find_node_id(name)
        if node_id is None:
            return {}
        result = self._store.constraint_entails(
            node_id, parameter, predicate, assumptions=assumptions, max_depth=max_depth
        )
        return _entailment_to_dict(result) if result is not None else {}

    def annotate_precondition(
        self,
        name: str,
        parameter: int,
        predicate: ConstraintExpr,
        *,
        semantics: str,
        assumptions: tuple[str, ...] = (),
        source: str = "manual",
        description: str = "Input precondition",
    ) -> bool:
        """Attach a typed parameter policy to the declaration's current signature."""
        node_id = self._store.find_node_id(name)
        if node_id is None:
            return False
        requirement = ConstraintRequirement(
            parameter,
            predicate,
            self._store.signature_digest(node_id),
            semantics,
            assumptions=assumptions,
        )
        return self._store.add_annotation(
            node_id,
            Annotation(AnnotationKind.PRECONDITION, description, source, requirement=requirement),
        )

    def check_preconditions(
        self, name: str, *, assumptions: tuple[str, ...] = (), max_depth: int = 8
    ) -> list[dict[str, Any]]:
        """Check typed policies without accepting their saved assumptions automatically."""
        node_id = self._store.find_node_id(name)
        if node_id is None:
            return []
        return [
            _precondition_to_dict(result)
            for result in self._store.check_preconditions(
                node_id, assumptions=assumptions, max_depth=max_depth
            )
        ]

    def annotations_of(
        self,
        name: str,
        kind: AnnotationKind | None = None,
    ) -> list[dict[str, Any]]:
        """Get annotations for a node, optionally filtered by kind."""
        node_id = self._store.find_node_id(name)
        if node_id is None:
            return []
        annotations = self._store.annotations_for(node_id)
        if kind is not None:
            annotations = [a for a in annotations if a.kind == kind]
        return [_annotation_to_dict(a) for a in annotations]

    def clear_annotations(
        self,
        name: str,
        kind: AnnotationKind | None = None,
    ) -> bool:
        """Remove annotations from a node.

        Returns False if the node is not found.
        """
        node_id = self._store.find_node_id(name)
        if node_id is None:
            return False
        return self._store.clear_annotations(node_id, kind)

    def summary(self) -> dict[str, Any]:
        """Return a summary of the code graph."""
        store = self._store
        graph = store._graph  # noqa: SLF001
        funcs = [n for n in graph.nodes.values() if n.kind.value in ("function", "method")]
        call_edges = [e for e in graph.edges if e.kind.value == "calls"]
        source_file_counts = store.source_file_counts()
        return {
            "total_nodes": len(graph.nodes),
            "functions": len(funcs),
            "classes": sum(1 for n in graph.nodes.values() if n.kind.value == "class"),
            "proxies": sum(1 for n in graph.nodes.values() if n.kind.value == "proxy"),
            "call_edges": len(call_edges),
            "dependencies": list(graph.dependencies),
            "entrypoints": len(graph.entrypoints),
            "languages": list(source_file_counts),
            "source_files": sum(source_file_counts.values()),
            "source_file_counts": source_file_counts,
            "parse_diagnostics": self.parse_diagnostics(),
        }

    def source_policy(self) -> dict[str, object]:
        """Report selected roots, exclusions, and the disposition of each source file."""
        return self._store.source_policy()

    def add_entrypoint_evidence(self, evidence: EntrypointEvidence) -> None:
        """Store source evidence; this does not label a node externally reachable."""
        self._store.add_entrypoint_evidence(evidence)

    def entrypoint_evidence(self, name: str | None = None) -> list[dict[str, Any]]:
        """Return source occurrences, their bindings, and remaining uncertainty."""
        node_id = self._store.find_node_id(name) if name is not None else None
        if name is not None and node_id is None:
            return []
        reported = {node for node, _tag in self._store.all_entrypoints()}
        return [
            {
                "id": fact.id,
                **asdict(fact),
                "details": dict(fact.details),
                "unresolved": list(fact.unresolved),
                "arguments": list(fact.arguments),
                "reported": fact.node_id in reported,
            }
            for fact in self._store.entrypoint_evidence(node_id)
        ]

    def entrypoint_candidates(self, name: str | None = None) -> list[dict[str, Any]]:
        """Return discovery evidence for nodes outside the reported attack surface."""
        return [fact for fact in self.entrypoint_evidence(name) if not fact["reported"]]

    def parse_diagnostics(self) -> list[dict[str, Any]]:
        """Report grammar errors and explicitly unsupported source constructs.

        An empty list means no diagnostic was recorded, not that every language
        feature was modeled. Inspected-file counts remain independent.
        """
        return [asdict(item) for item in self._store.parse_diagnostics()]

    def unresolved_relationships(self) -> list[dict[str, Any]]:
        """Report raw relationships with absent endpoints and the exclusion reason."""
        graph = self._store._graph  # noqa: SLF001
        return [
            {
                **_edge_to_dict(edge),
                "missing_source": edge.source_id not in graph.nodes,
                "missing_target": edge.target_id not in graph.nodes,
                "reason": dict(edge.attributes).get("unresolved_reason", "endpoint_not_in_graph"),
                "location": asdict(edge.location) if edge.location is not None else None,
            }
            for edge in self._store.unresolved_relationships()
        ]

    def unresolved_calls(self, name: str | None = None) -> list[dict[str, Any]]:
        """Report unresolved call sites, including raw targets and source spans.

        ``name`` restricts the report to one caller. A missing caller returns
        ``[]``; omitting it reports every unresolved call in the graph.
        """
        node_id = self._store.find_node_id(name) if name is not None else None
        if name is not None and node_id is None:
            return []
        result: list[dict[str, Any]] = []
        for edge in self._store.unresolved_calls(node_id):
            target = self._store.unit(edge.target_id)
            attributes = dict(target.attributes) if target is not None else {}
            raw_target = str(
                dict(edge.attributes).get(
                    "raw_target", attributes.get("raw_symbol", edge.target_id)
                )
            )
            row = _edge_to_dict(edge)
            row["raw_target"] = raw_target
            row["callee"] = raw_target.rsplit(".", 1)[-1].rsplit(":", 1)[-1].strip()
            row["location"] = asdict(edge.location) if edge.location is not None else None
            result.append(row)
        return result

    def call_resolution(self) -> dict[str, Any]:
        """Count graph call sites and group unresolved targets by callee label.

        These counts describe extracted edges, not completeness of the source
        program: opaque macros and implicit calls may contribute no edges.
        """
        calls = self._store.call_edges()
        unresolved = self.unresolved_calls()
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in unresolved:
            grouped.setdefault(row["callee"], []).append(row)
        return {
            "call_sites": len(calls),
            "resolved_call_sites": len(calls) - len(unresolved),
            "unresolved_call_sites": len(unresolved),
            "unresolved_targets": len({row["target"] for row in unresolved}),
            "affected_callers": len({row["source"] for row in unresolved}),
            "unresolved_by_callee": [
                {
                    "callee": callee,
                    "call_sites": len(grouped[callee]),
                    "targets": len({row["target"] for row in grouped[callee]}),
                }
                for callee in sorted(grouped, key=lambda name: (-len(grouped[name]), name))
            ],
        }

    def preanalysis(self) -> dict[str, Any]:
        """Run all pre-analysis passes and return a summary.

        Computes blast radius, entry point enumeration, privilege
        boundary crossings, and taint propagation. Results are
        stored as annotations and subgraphs on the graph.
        """
        return run_preanalysis(self._store)

    def augment_sarif(self, sarif_path: str, *, replace_existing: bool = True) -> dict[str, Any]:
        """Import SARIF findings, replacing prior SARIF imports unless disabled."""
        return augment_from_sarif(self._store, sarif_path, replace_existing=replace_existing)

    def augment_weaudit(
        self, weaudit_path: str, *, replace_existing: bool = True
    ) -> dict[str, Any]:
        """Import weAudit findings, replacing prior weAudit imports unless disabled."""
        return augment_from_weaudit(self._store, weaudit_path, replace_existing=replace_existing)

    def augment_binary(
        self,
        graph_path: str,
        *,
        connect_sources: bool = True,
    ) -> dict[str, Any]:
        """Import a Trailmark binary graph JSON file into this graph."""
        return augment_from_binary_graph(
            self._store,
            graph_path,
            connect_sources=connect_sources,
        )

    def augment_binary_file(
        self,
        path: str,
        *,
        options: BinaryImportOptions | None = None,
    ) -> dict[str, Any]:
        """Inspect a linked native image and atomically attach binary evidence."""
        return augment_binary_file(self._store, path, options=options)

    def binary_artifacts(self) -> list[dict[str, Any]]:
        """Return identity, decoding provenance, and coverage for each image slice."""
        return [asdict(artifact) for artifact in self._store.binary_artifacts()]

    def binary_ranges(
        self,
        name: str,
        *,
        artifact: str | None = None,
        line: int | None = None,
    ) -> list[dict[str, Any]]:
        """Find compiled ranges; a line filter returns matching source subranges."""
        if line is not None and (not isinstance(line, int) or isinstance(line, bool) or line <= 0):
            raise ValueError("line must be a positive integer")
        node_id = self._store.find_node_id(name)
        if node_id is None:
            return []
        return [
            {**asdict(row), "source_mappings": [asdict(mapping) for mapping in mappings]}
            for row, mappings in self._store.binary_ranges_for_node(
                node_id, artifact=artifact, line=line
            )
        ]

    def source_at_address(
        self,
        artifact: str,
        address: int,
        *,
        address_kind: str = "va",
    ) -> list[dict[str, Any]]:
        """Find source occurrences and inline frames at an artifact-specific address."""
        return [
            asdict(mapping)
            for mapping in self._store.source_at_address(
                artifact, address, address_kind=address_kind
            )
        ]

    def disassemble_binary(
        self,
        artifact: str,
        start: int,
        end: int,
        *,
        address_kind: str = "va",
        max_instructions: int = 256,
    ) -> dict[str, Any]:
        """Verify the artifact hash and return bounded instructions and source evidence."""
        result = disassemble_binary(
            self._store,
            artifact,
            start,
            end,
            address_kind=address_kind,
            max_instructions=max_instructions,
        )
        return {**asdict(result), "complete": not result.truncated and not result.diagnostics}

    def findings(
        self,
        kind: AnnotationKind | None = None,
    ) -> list[dict[str, Any]]:
        """Return all nodes with finding or audit_note annotations.

        If kind is provided, filters to that specific kind.
        Otherwise returns nodes with either FINDING or AUDIT_NOTE.
        """
        finding_kinds = {AnnotationKind.FINDING, AnnotationKind.AUDIT_NOTE}
        if kind is not None:
            finding_kinds = {kind}
        graph = self._store._graph  # noqa: SLF001
        results: list[dict[str, Any]] = []
        for node_id, anns in graph.annotations.items():
            matching = [a for a in anns if a.kind in finding_kinds]
            if not matching:
                continue
            node = graph.nodes.get(node_id)
            if node is None:
                continue
            entry = _unit_to_dict(node)
            entry["findings"] = [_annotation_to_dict(a) for a in matching]
            results.append(entry)
        return results

    def subgraph(self, name: str) -> list[dict[str, Any]]:
        """Return nodes in a named subgraph."""
        node_ids = self._store.subgraph(name)
        graph = self._store._graph  # noqa: SLF001
        return [_unit_to_dict(graph.nodes[nid]) for nid in sorted(node_ids) if nid in graph.nodes]

    def subgraph_edges(
        self,
        name: str,
        *,
        edge_kinds: tuple[str | EdgeKind, ...] | None = None,
    ) -> list[dict[str, Any]]:
        """Return induced edges whose endpoints are both in a named subgraph."""
        kinds = None if edge_kinds is None else _coerce_edge_kinds(edge_kinds)
        return [_edge_to_dict(e) for e in self._store.subgraph_edges(name, kinds)]

    def subgraph_names(self) -> list[str]:
        """Return all registered subgraph names."""
        return sorted(self._store.all_subgraphs())

    def generic_parameters(self, name: str) -> list[dict[str, Any]]:
        """Return generic type parameters declared by the named node."""
        unit = self._store.find_node(name)
        if unit is None:
            return []
        return [_type_parameter_to_dict(tp) for tp in unit.type_parameters]

    def type_references(self, name: str) -> list[dict[str, Any]]:
        """Return parameter, return, exception, and generic-bound type refs."""
        unit = self._store.find_node(name)
        if unit is None:
            return []
        refs = unit_type_refs(unit)
        return [_type_ref_to_dict(ref) for ref in refs]

    def to_json(self, indent: int = 2) -> str:
        """Export topology, selected node metadata, subgraphs, and summary.

        Includes the exporting Trailmark version and JSON schema version.
        Annotations, entrypoint tags, and call-site locations are omitted;
        this export does not preserve all analysis state for persistence.
        """
        graph = self._store._graph  # noqa: SLF001
        data = {
            "trailmark_version": __version__,
            "schema_version": 1,
            "language": graph.language,
            "root_path": graph.root_path,
            "summary": self.summary(),
            "nodes": {nid: _unit_to_dict(node) for nid, node in graph.nodes.items()},
            "edges": [_edge_to_dict(e) for e in graph.edges],
            "subgraphs": {name: sorted(ids) for name, ids in self._store.all_subgraphs().items()},
        }
        if graph.source_policy:
            data["source_policy"] = self.source_policy()
        if unresolved := self.unresolved_relationships():
            data["unresolved_relationships"] = unresolved
        if support := self.exception_support():
            data["exception_support"] = support
        if graph.entrypoint_evidence:
            data["entrypoint_evidence"] = self.entrypoint_evidence()
        if graph.binary_artifacts:
            data["binary_artifacts"] = {
                key: asdict(value) for key, value in graph.binary_artifacts.items()
            }
            data["binary_ranges"] = {
                key: asdict(value) for key, value in graph.binary_ranges.items()
            }
            data["binary_source_mappings"] = {
                key: asdict(value) for key, value in graph.binary_source_mappings.items()
            }
        return json.dumps(data, indent=indent, default=str)


def _annotation_to_dict(ann: Annotation) -> dict[str, Any]:
    """Convert an Annotation to a serializable dict."""
    result: dict[str, Any] = {
        "kind": ann.kind.value,
        "description": ann.description,
        "source": ann.source,
        **ann.clause_metadata(),
    }
    if ann.constraint is not None:
        result["constraint"] = asdict(ann.constraint)
    if ann.requirement is not None:
        result["requirement"] = asdict(ann.requirement)
    if ann.location is not None:
        result["location"] = asdict(ann.location)
    return result


def _entailment_to_dict(result: ConstraintEntailment) -> dict[str, Any]:
    return {
        "result": result.result,
        "summary_status": result.summary.status,
        "gaps": result.summary.gaps,
        "sites": [{**asdict(site.contribution), "result": site.result} for site in result.sites],
    }


def _precondition_to_dict(result: PreconditionCheck) -> dict[str, Any]:
    return {
        "description": result.description,
        "source": result.source,
        "requirement": asdict(result.requirement),
        "status": result.status,
        "gaps": result.gaps,
        "summary_status": result.entailment.summary.status if result.entailment else "unknown",
        "sites": _entailment_to_dict(result.entailment)["sites"] if result.entailment else [],
    }


def _group_to_dict(group: CallGroup) -> dict[str, Any]:
    return {
        "members": list(group.members),
        "calls": [{"source": source, "target": target} for source, target in group.calls],
    }


def _unit_to_dict(unit: CodeUnit) -> dict[str, Any]:
    """Convert a CodeUnit to a serializable dict."""
    d = asdict(unit)
    d["kind"] = unit.kind.value
    if not unit.exception_events:
        d.pop("exception_events", None)
    else:
        d["exception_events"] = [_exception_event_to_dict(event) for event in unit.exception_events]
    if unit.origin == NodeOrigin.SOURCE:
        d.pop("origin", None)
    else:
        d["origin"] = unit.origin.value
    if not unit.type_parameters:
        d.pop("type_parameters", None)
    if unit.attributes:
        d["attributes"] = _attributes_to_dict(unit.attributes)
    else:
        d.pop("attributes", None)
    return d


def _exception_event_to_dict(event: ExceptionEvent) -> dict[str, Any]:
    result = asdict(event)
    result["kind"] = event.kind.value
    result["confidence"] = event.confidence.value
    return result


def _call_binding(edge: CodeEdge) -> dict[str, Any]:
    """Expose well-formed source guards without requiring them in older graphs."""
    binding: dict[str, Any] = {"target_id": edge.target_id, "confidence": edge.confidence.value}
    raw = dict(edge.attributes).get("conditional_guards")
    if not isinstance(raw, str):
        return binding
    try:
        guards = json.loads(raw)
    except (ValueError, RecursionError):
        return binding
    if (
        isinstance(guards, list)
        and guards
        and all(
            isinstance(test, dict)
            and test.keys() == {"expression", "value"}
            and isinstance(test["expression"], str)
            and test["expression"].strip()
            and isinstance(test["value"], bool)
            for test in guards
        )
    ):
        binding["conditional_guards"] = guards
    return binding


def _edge_to_dict(edge: CodeEdge) -> dict[str, Any]:
    """Convert a CodeEdge to a serializable dict."""
    result: dict[str, Any] = {
        "source": edge.source_id,
        "target": edge.target_id,
        "kind": edge.kind.value,
        "confidence": edge.confidence.value,
    }
    if edge.attributes:
        result["attributes"] = _attributes_to_dict(edge.attributes)
    if (
        edge.kind in {EdgeKind.READS, EdgeKind.WRITES, EdgeKind.REFERENCES}
        and edge.location is not None
    ):
        result["location"] = asdict(edge.location)
    return result


def _coerce_edge_kinds(values: tuple[str | EdgeKind, ...]) -> frozenset[EdgeKind]:
    """Convert public edge-kind values into EdgeKind members."""
    return frozenset(value if isinstance(value, EdgeKind) else EdgeKind(value) for value in values)


def _attributes_to_dict(attributes: tuple[tuple[str, Any], ...]) -> dict[str, Any]:
    return dict(attributes)


def _type_ref_to_dict(type_ref: TypeRef) -> dict[str, Any]:
    return {
        "name": type_ref.name,
        "module": type_ref.module,
        "generic_args": [_type_ref_to_dict(arg) for arg in type_ref.generic_args],
    }


def _type_parameter_to_dict(type_parameter: TypeParameter) -> dict[str, Any]:
    return {
        "name": type_parameter.name,
        "constraints": [_type_ref_to_dict(t) for t in type_parameter.constraints],
        "default": (
            _type_ref_to_dict(type_parameter.default)
            if type_parameter.default is not None
            else None
        ),
        "variance": type_parameter.variance,
    }


def _sort_by_complexity(nodes: list[CodeUnit]) -> list[CodeUnit]:
    """Sort nodes by cyclomatic complexity, descending."""
    return sorted(
        nodes,
        key=lambda n: n.cyclomatic_complexity or 0,
        reverse=True,
    )
