"""Compare portable semantic evidence while retaining repeated source occurrences."""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from dataclasses import asdict, fields, is_dataclass
from enum import Enum
from typing import Any, cast

from trailmark.analysis.constraint_freshness import signature_digest, stale_reasons
from trailmark.models.annotations import Annotation
from trailmark.models.constraints import (
    CallArgument,
    CallSite,
    ConstraintClaim,
    ConstraintRequirement,
)
from trailmark.models.edges import CodeEdge, EdgeKind
from trailmark.models.entrypoints import EntrypointEvidence
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import (
    CodeUnit,
    NodeKind,
    NodeOrigin,
    SourceLocation,
    conditional_guards,
)
from trailmark.models.source_paths import SourcePathIndex

type _Record = tuple[dict[str, Any], SourceLocation | None]
type _Value = None | bool | int | float | str | list[_Value] | dict[str, _Value]


def _key(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _relationship_order(
    item: tuple[CodeEdge, list[dict[str, str | bool]] | None],
) -> tuple[int, int, str, str]:
    """Break source-position ties by the evidence that participates in the diff."""
    edge, guards = item
    loc = edge.location
    line, column = (loc.start_line, loc.start_col or 0) if loc else (0, 0)
    return line, column, _key(guards) if guards else "", edge.confidence.value


def _children(value: object) -> tuple[object, ...]:
    if isinstance(value, Enum):
        return (value.value,)
    if is_dataclass(value) and not isinstance(value, type):
        return tuple(getattr(value, field.name) for field in fields(value))
    if isinstance(value, (tuple, list)):
        return tuple(value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return ()
    raise TypeError(f"Unsupported diff evidence value: {type(value).__name__}")


def _assemble(value: object, items: list[_Value]) -> _Value:
    if isinstance(value, Enum):
        return items[0]
    if is_dataclass(value):
        return {field.name: items[index] for index, field in enumerate(fields(value))}
    if isinstance(value, (tuple, list)):
        return items
    return cast(None | bool | int | float | str, value)


def _value(value: object) -> _Value:
    """Encode without Python recursion, retaining the model's 128-level expressions."""
    pending = [(value, 0, False)]
    results: list[_Value] = []
    while pending:
        current, depth, visited = pending.pop()
        if depth > 512:
            raise ValueError("Diff evidence nesting exceeds 512")
        children = _children(current)
        if not visited:
            pending.append((current, depth, True))
            pending.extend((child, depth + 1, False) for child in reversed(children))
            continue
        count = len(children)
        items = results[-count:] if count else []
        if count:
            del results[-count:]
        results.append(_assemble(current, items))
    return results[0]


def _operand(argument: CallArgument | None) -> dict[str, Any] | None:
    if argument is None:
        return None
    return {
        "index": argument.index,
        "expression": argument.expression,
        "expression_bytes": argument.expression_bytes,
        "kind": argument.kind,
        "name": argument.name,
    }


def _positionless(local: str, source_name: str) -> str:
    """Strip generated positions while preserving literal source names containing @digits."""
    pattern = r"@\d+(?:_\d+)?"
    generated = re.match(r"\$(?:lambda|block|returned|closure|anonymous)@", source_name)
    if "@" in source_name and not generated:
        prefix, found, suffix = local.rpartition(source_name)
        if found:
            return re.sub(pattern, "", prefix) + source_name + re.sub(pattern, "", suffix)
    return re.sub(pattern, "", local)


def _proxy_identity(unit: CodeUnit) -> dict[str, Any]:
    """Keep a proxy's full scope rather than the location of its first caller."""
    attributes = dict(unit.attributes)
    return {
        "proxy": unit.id,
        "kind": unit.kind.value,
        "origin": unit.origin.value,
        "name": unit.name,
        "proxy_kind": attributes.get("proxy_kind"),
        "raw_symbol": attributes.get("raw_symbol"),
    }


class EvidenceContext:
    def __init__(self, graph: CodeGraph) -> None:
        self.graph = graph
        self._source_paths = SourcePathIndex(graph)
        self._sources: dict[str, dict[str, str]] = {}
        self.nodes = self._node_identities()
        self.bindings: dict[tuple[str, SourceLocation | None], list[CodeEdge]] = defaultdict(list)
        for edge in graph.edges:
            if edge.kind == EdgeKind.CALLS:
                self.bindings[edge.source_id, edge.location].append(edge)
        self.sites = self._site_identities()
        self.entrypoints = {
            fact.id: self._entrypoint_identity(fact) for fact in graph.entrypoint_evidence.values()
        }
        self.entrypoints = self._entrypoint_identities()

    def source(self, path: str) -> dict[str, str]:
        if path in self._sources:
            return self._sources[path]
        try:
            root, relative = self._source_paths.key(path)
        except ValueError:
            result = {"unresolved": path}
        else:
            result = {"root": root, "relative": relative}
        self._sources[path] = result
        return result

    def node(self, node_id: str | None) -> dict[str, Any] | None:
        if node_id is None:
            return None
        return self.nodes.get(node_id, {"unresolved": node_id})

    def _node_identities(self) -> dict[str, dict[str, Any]]:
        counts: Counter[str] = Counter()
        identities = {}
        names: dict[tuple[str, str], str] = {}
        units = sorted(
            self.graph.nodes.values(),
            key=lambda unit: (
                unit.location.file_path,
                unit.location.start_line,
                unit.location.start_col or 0,
                unit.id,
            ),
        )
        for unit in units:
            if unit.kind == NodeKind.PROXY or unit.origin == NodeOrigin.PROXY:
                identity = _proxy_identity(unit)
            else:
                source = self.source(unit.location.file_path)
                local = unit.id.removeprefix(f"{source.get('root', '')}::")
                local_name = local.partition(":")[2] or local
                owner, separator, member = local_name.rpartition(".")
                parent = names.get((unit.location.file_path, owner))
                name = (
                    parent + separator + _positionless(member, unit.name)
                    if parent is not None
                    else _positionless(local_name, unit.name)
                )
                names[unit.location.file_path, local_name] = name
                identity = {"source": source, "name": name}
            key = _key(identity)
            counts[key] += 1
            identities[unit.id] = {**identity, "occurrence": counts[key]}
        return identities

    def _site_identities(self) -> dict[str, dict[str, Any]]:
        counts: Counter[str] = Counter()
        identities = {}
        ordered = sorted(
            self.graph.call_sites.values(),
            key=lambda site: (
                site.caller_id,
                site.source_key,
                site.location.start_line,
                site.location.start_col or 0,
                site.id,
            ),
        )
        for site in ordered:
            identity = {
                "caller": self.node(site.caller_id),
                "source": {"root": site.source_key[0], "relative": site.source_key[1]},
                "language": site.language,
                "syntax": site.syntax,
                "syntax_bytes": site.syntax_bytes,
            }
            key = _key(identity)
            counts[key] += 1
            identities[site.id] = {**identity, "occurrence": counts[key]}
        return identities

    def reference(self, value: object) -> _Value:
        if not isinstance(value, str):
            return _value(value)
        if value in self.sites:
            return {"call": self.sites[value]}
        if value in self.entrypoints:
            return {"entrypoint": self.entrypoints[value]}
        match = re.fullmatch(
            r"(argument_mapping|identity_parameter_value):(call:[0-9a-f]{24}):(.*)", value
        )
        if match:
            operation, site_id, argument = match.groups()
            return {
                "assumption": operation,
                "call": self.sites.get(site_id, {"missing": True}),
                "argument": argument,
            }
        operation, separator, node_id = value.partition(":")
        if separator and operation in {"complete_callers", "exclude_external_entrypoint"}:
            return {"assumption": operation, "node": self.node(node_id)}
        return value

    def _entrypoint_identity(self, fact: EntrypointEvidence) -> dict[str, Any]:
        return {
            "node": self.node(fact.node_id),
            "source": self.source(fact.location.file_path),
            "source_node": self.node(fact.source_id),
            "basis": fact.basis,
            "rule": fact.rule,
            "symbol": fact.symbol,
            "binding": fact.binding,
        }

    def _entrypoint_identities(self) -> dict[str, dict[str, Any]]:
        counts: Counter[str] = Counter()
        identities = {}
        records = [
            (fact, self._entrypoint_payload(fact))
            for fact in self.graph.entrypoint_evidence.values()
        ]
        ordered = sorted(
            records,
            key=lambda record: (
                record[0].location.file_path,
                record[0].location.start_line,
                record[0].location.start_col or 0,
                _key(record[1]),
            ),
        )
        for fact, identity in ordered:
            key = _key(identity)
            counts[key] += 1
            identities[fact.id] = {**identity, "occurrence": counts[key]}
        return identities

    def _entrypoint_payload(self, fact: EntrypointEvidence) -> dict[str, Any]:
        return {
            **self.entrypoints[fact.id],
            "details": sorted(
                ((name, self.reference(value)) for name, value in fact.details), key=_key
            ),
            "arguments": fact.arguments,
            "unresolved": sorted((self.reference(value) for value in fact.unresolved), key=_key),
        }

    def _binding(self, edge: CodeEdge) -> dict[str, Any]:
        return {
            "target": self.node(edge.target_id),
            "confidence": edge.confidence.value,
            "attributes": sorted(
                ((name, self.reference(value)) for name, value in edge.attributes), key=_key
            ),
        }

    def call(self, site: CallSite) -> dict[str, Any]:
        return {
            **self.sites[site.id],
            "arguments": [_operand(argument) for argument in site.arguments],
            "receiver": _operand(site.receiver),
            "execution": site.execution,
            "gaps": sorted(site.gaps),
            "bindings": sorted(
                (self._binding(edge) for edge in self.bindings[site.caller_id, site.location]),
                key=_key,
            ),
        }

    def claim(self, caller: str, claim: ConstraintClaim) -> dict[str, Any]:
        reasons = stale_reasons(self.graph, claim)
        return {
            "call": self.sites.get(
                claim.call_site_id, {"caller": self.node(caller), "missing": True}
            ),
            "predicate": _value(claim.predicate),
            "semantics": claim.semantics,
            "evidence": sorted(
                (self.source(item.location.file_path) for item in claim.evidence), key=_key
            ),
            "assumptions": sorted((self.reference(item) for item in claim.assumptions), key=_key),
            "justification": claim.justification,
            "provenance": _value(claim.provenance),
            "grammar_version": claim.grammar_version,
            "active": not reasons,
            "stale_reasons": reasons,
        }

    def requirement(self, owner: str, policy: ConstraintRequirement) -> dict[str, Any]:
        return {
            "parameter": policy.parameter,
            "predicate": _value(policy.predicate),
            "semantics": policy.semantics,
            "assumptions": sorted((self.reference(item) for item in policy.assumptions), key=_key),
            "grammar_version": policy.grammar_version,
            "stale": owner not in self.graph.nodes
            or policy.signature_sha256 != signature_digest(self.graph, owner),
        }

    def annotation(self, owner: str, annotation: Annotation) -> dict[str, Any]:
        return {
            "node": self.node(owner),
            "kind": annotation.kind.value,
            "description": annotation.description,
            "source": annotation.source,
            **annotation.clause_metadata(),
            "constraint": self.claim(owner, annotation.constraint)
            if annotation.constraint is not None
            else None,
            "requirement": self.requirement(owner, annotation.requirement)
            if annotation.requirement is not None
            else None,
        }

    def _relationship_guards(self) -> list[_Record]:
        """Number repeated relationships in source order, including unguarded sites."""
        result: list[_Record] = []
        groups: dict[tuple[str, str, EdgeKind], list[CodeEdge]] = {
            (edge.source_id, edge.target_id, edge.kind): []
            for edge in self.graph.edges
            if edge.kind != EdgeKind.CALLS
            and any(k == "conditional_guards" for k, _ in edge.attributes)
        }
        if not groups:
            return result
        for edge in self.graph.edges:
            group = groups.get((edge.source_id, edge.target_id, edge.kind))
            if group is not None:
                group.append(edge)
        for edges in groups.values():
            records = [(edge, conditional_guards(edge.attributes)) for edge in edges]
            if len(records) > 1:
                records.sort(key=_relationship_order)
            for occurrence, (edge, guards) in enumerate(records, 1):
                if not guards:
                    continue
                result.append(
                    (
                        {
                            "source": self.node(edge.source_id),
                            "target": self.node(edge.target_id),
                            "kind": edge.kind.value,
                            "confidence": edge.confidence.value,
                            "occurrence": occurrence,
                            "conditional_guards": guards,
                        },
                        edge.location,
                    )
                )
        return result

    def records(self) -> dict[str, list[_Record]]:
        return {
            "annotations": [
                (self.annotation(owner, annotation), annotation.location)
                for owner, annotations in self.graph.annotations.items()
                for annotation in annotations
            ],
            "relationship_guards": self._relationship_guards(),
            "call_sites": [
                (self.call(site), site.location) for site in self.graph.call_sites.values()
            ],
            "parse_diagnostics": [
                (
                    {
                        "source": self.source(item.location.file_path),
                        "language": item.language,
                        "grammar": item.grammar,
                        "kind": item.kind,
                        "message": item.message,
                    },
                    item.location,
                )
                for item in self.graph.parse_diagnostics
            ],
            "entrypoint_evidence": [
                (self.entrypoints[fact.id], fact.location)
                for fact in self.graph.entrypoint_evidence.values()
            ],
        }


def _multiset(before: list[_Record], after: list[_Record]) -> dict[str, Any]:
    def index(records: list[_Record]) -> dict[str, list[dict[str, Any]]]:
        indexed: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for payload, location in records:
            display = {"location": asdict(location)} if location is not None else {}
            identity = payload
            if "enclosing_location" in payload:
                identity = {k: v for k, v in payload.items() if k != "enclosing_location"}
            indexed[_key(identity)].append({**payload, **display})
        return indexed

    old, new = index(before), index(after)
    old_counts = Counter({key: len(records) for key, records in old.items()})
    new_counts = Counter({key: len(records) for key, records in new.items()})
    return {
        "added": [
            record
            for key, count in sorted((new_counts - old_counts).items())
            for record in new[key][:count]
        ],
        "removed": [
            record
            for key, count in sorted((old_counts - new_counts).items())
            for record in old[key][:count]
        ],
    }


def _subgraphs(before: EvidenceContext, after: EvidenceContext) -> dict[str, Any]:
    results = {}
    for name in sorted(before.graph.subgraphs.keys() | after.graph.subgraphs.keys()):
        old, new = before.graph.subgraphs.get(name), after.graph.subgraphs.get(name)
        result = _multiset(
            [({"node": before.node(node)}, None) for node in sorted(old or ())],
            [({"node": after.node(node)}, None) for node in sorted(new or ())],
        )
        if old is None or new is None or result["added"] or result["removed"]:
            results[name] = {**result, "created": old is None, "deleted": new is None}
    return results


def diff_evidence(before: CodeGraph, after: CodeGraph) -> dict[str, Any]:
    """Return semantic multiset changes with canonical occurrence references."""
    return compare_evidence(EvidenceContext(before), EvidenceContext(after))


def compare_evidence(old: EvidenceContext, new: EvidenceContext) -> dict[str, Any]:
    """Reuse the canonical identities already indexed for the node diff."""
    old_records, new_records = old.records(), new.records()
    return {
        **{name: _multiset(records, new_records[name]) for name, records in old_records.items()},
        "subgraphs": _subgraphs(old, new),
    }
