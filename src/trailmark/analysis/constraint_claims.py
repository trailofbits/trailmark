"""Export portable evidence and import it without accepting attestations or relocations."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast

from trailmark.analysis.constraint_freshness import relocation_candidates, stale_reasons
from trailmark.analysis.constraints import _validate_operands, validate_claim
from trailmark.models.annotations import Annotation, AnnotationKind
from trailmark.models.claim_files import (
    ClaimEvidence,
    ClaimImportReport,
    ClaimRecord,
    ClaimSiteHint,
    ConstraintClaims,
    OrphanedClaim,
    PortableClaim,
    StaleClaim,
)
from trailmark.models.constraints import ClaimProvenance, ConstraintClaim, ConstraintEvidence
from trailmark.models.edges import EdgeKind
from trailmark.models.snapshot import _decode, _encode
from trailmark.models.source_paths import source_path_key, source_roots

if TYPE_CHECKING:
    from trailmark.models.graph import CodeGraph


def _portable_evidence(graph: CodeGraph, evidence: ConstraintEvidence) -> ClaimEvidence:
    location = evidence.location
    return ClaimEvidence(
        source_path_key(graph, location.file_path),
        location.start_line,
        location.end_line,
        evidence.source_sha256,
        start_col=location.start_col,
        end_col=location.end_col,
    )


def _site_hint(graph: CodeGraph, caller: str, claim: ConstraintClaim) -> ClaimSiteHint:
    site = graph.call_sites.get(claim.call_site_id)
    if site is None:
        location = graph.nodes[caller].location
        return ClaimSiteHint(
            caller, source_path_key(graph, location.file_path), location.start_line, ""
        )
    callees = tuple(
        sorted(
            {
                edge.target_id
                for edge in graph.edges
                if edge.kind == EdgeKind.CALLS
                and edge.source_id == caller
                and edge.location == site.location
            }
        )
    )
    return ClaimSiteHint(
        caller,
        site.source_key,
        site.location.start_line,
        site.syntax,
        callees=callees,
        operands=tuple(argument.expression for argument in site.arguments),
    )


def export_claims(graph: CodeGraph) -> ConstraintClaims:
    """Retain root names and historical digests without snapshot version coupling."""
    records = []
    for caller, node_annotations in sorted(graph.annotations.items()):
        for annotation in node_annotations:
            claim = annotation.constraint
            if claim is None:
                continue
            validate_claim(graph, caller, claim, require_current=False)
            payload = PortableClaim(
                claim.call_site_id,
                claim.predicate,
                claim.dependencies,
                claim.semantics,
                tuple(_portable_evidence(graph, item) for item in claim.evidence),
                assumptions=claim.assumptions,
                justification=claim.justification,
                grammar_version=claim.grammar_version,
                provenance=claim.provenance,
            )
            records.append(
                ClaimRecord(
                    caller,
                    annotation.description,
                    annotation.source,
                    payload,
                    _site_hint(graph, caller, claim),
                )
            )
    return ConstraintClaims(tuple(records))


def _validate_wire_depth(records: object) -> None:
    pending = [(records, 0)]
    while pending:
        value, depth = pending.pop()
        if depth > 512:
            raise ValueError("Constraint claims JSON nesting exceeds 512")
        if isinstance(value, dict):
            pending.extend((item, depth + 1) for item in value.values())
        elif isinstance(value, list):
            pending.extend((item, depth + 1) for item in value)


def read_claims(records: object) -> ConstraintClaims:
    """Validate the complete artifact before attaching any record to a graph."""
    _validate_wire_depth(records)
    try:
        return _decode(records, ConstraintClaims, "claims")
    except (TypeError, KeyError, RecursionError) as error:
        raise ValueError(f"Invalid constraint claim file: {error}") from error


def claims_to_dict(claims: ConstraintClaims | ClaimImportReport) -> dict[str, Any]:
    """Encode the artifact or report using only JSON data."""
    return cast(dict[str, Any], _encode(claims))


def _evidence_path(graph: CodeGraph, key: tuple[str, str]) -> str:
    observed = next(
        (path for path in graph.source_digests if source_path_key(graph, path) == key), None
    )
    if observed is not None:
        return observed
    roots = dict(source_roots(graph))
    if key[0] not in roots:
        raise ValueError(f"Unknown claim evidence root: {key[0]}")
    root = roots[key[0]]
    path = str(root / key[1])
    if path in graph.source_digests:
        raise ValueError("Claim evidence source ownership differs from its named root")
    return path


def _imported_annotation(graph: CodeGraph, record: ClaimRecord) -> Annotation:
    claim = record.claim.with_evidence(
        tuple(
            item.at_path(_evidence_path(graph, item.source_key)) for item in record.claim.evidence
        )
    )
    attestation = ClaimProvenance(record.source, claim.justification)
    provenance = claim.provenance
    if not provenance or provenance[-1] != attestation:
        provenance = (*provenance, attestation)
    claim = replace(claim, justification="asserted", provenance=provenance)
    return Annotation(AnnotationKind.CONSTRAINT, record.description, record.source, claim)


def _identity(caller: str, annotation: Annotation) -> str:
    claim = annotation.constraint
    if claim is None:
        raise ValueError("Claim identity requires a constraint annotation")
    payload = replace(
        annotation, constraint=replace(claim, justification="asserted", provenance=())
    )
    return json.dumps([caller, _encode(payload)], separators=(",", ":"))


def _orphan(graph: CodeGraph, record: ClaimRecord) -> OrphanedClaim:
    hint = record.site
    candidates = relocation_candidates(
        graph,
        caller_id=hint.caller,
        source_key=hint.source_key,
        line=hint.line,
        callees=hint.callees,
        operands=hint.operands,
    )
    return OrphanedClaim(record, candidates)


def _stage_claim(
    graph: CodeGraph,
    record: ClaimRecord,
    identities: set[str],
    attached: list[tuple[str, Annotation]],
    stale: list[StaleClaim],
) -> int:
    """Stage one exact-site claim and return its duplicate count."""
    site = graph.call_sites[record.claim.call_site_id]
    if site.source_key != record.site.source_key:
        raise ValueError("Claim site source key does not match its occurrence")
    annotation = _imported_annotation(graph, record)
    claim = cast(ConstraintClaim, annotation.constraint)
    validate_claim(graph, record.caller, claim, require_current=False)
    identity = _identity(record.caller, annotation)
    if identity in identities:
        return 1
    identities.add(identity)
    reasons = stale_reasons(graph, claim)
    if reasons:
        stale.append(StaleClaim(record, reasons))
    attached.append((record.caller, annotation))
    return 0


def import_claims(graph: CodeGraph, records: ConstraintClaims) -> ClaimImportReport:
    """Attach exact occurrences atomically; candidates remain inactive review hints."""
    identities = {
        _identity(caller, annotation)
        for caller, annotations in graph.annotations.items()
        for annotation in annotations
        if annotation.constraint is not None
    }
    attached: list[tuple[str, Annotation]] = []
    stale: list[StaleClaim] = []
    orphaned: list[OrphanedClaim] = []
    duplicates = 0
    for record in records.claims:
        _validate_operands(None, record.claim.predicate)
        if record.claim.call_site_id not in graph.call_sites:
            orphaned.append(_orphan(graph, record))
        else:
            duplicates += _stage_claim(graph, record, identities, attached, stale)
    for caller, annotation in attached:
        graph.annotations.setdefault(caller, []).append(annotation)
    return ClaimImportReport(len(attached), duplicates, tuple(stale), tuple(orphaned))
