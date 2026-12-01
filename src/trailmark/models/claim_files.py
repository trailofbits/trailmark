"""Portable constraint artifacts with versioning independent of analysis snapshots."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from trailmark.models.constraints import (
    CallSite,
    ClaimDependencies,
    ClaimProvenance,
    ConstraintClaim,
    ConstraintEvidence,
    ConstraintExpr,
    _validate_source_key,
)
from trailmark.models.nodes import SourceLocation


@dataclass(frozen=True)
class ClaimEvidence:
    source_key: tuple[str, str]
    start_line: int
    end_line: int
    source_sha256: str
    start_col: int | None = field(default=None, kw_only=True)
    end_col: int | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        _validate_source_key(self.source_key)
        self.at_path(self.source_key[1])

    def at_path(self, path: str) -> ConstraintEvidence:
        """Restore a source span only after resolving its named root."""
        return ConstraintEvidence(
            SourceLocation(path, self.start_line, self.end_line, self.start_col, self.end_col),
            self.source_sha256,
        )


@dataclass(frozen=True)
class ClaimSiteHint:
    caller: str
    source_key: tuple[str, str]
    line: int
    syntax: str
    callees: tuple[str, ...] = field(default=(), kw_only=True)
    operands: tuple[str, ...] = field(default=(), kw_only=True)

    def __post_init__(self) -> None:
        _validate_source_key(self.source_key)
        if not isinstance(self.caller, str) or not self.caller.strip():
            raise ValueError("Claim hints require a caller")
        if type(self.line) is not int or self.line < 1:
            raise ValueError("Claim hints require a positive source line")


@dataclass(frozen=True)
class PortableClaim:
    call_site_id: str
    predicate: ConstraintExpr
    dependencies: ClaimDependencies
    semantics: str
    evidence: tuple[ClaimEvidence, ...]
    assumptions: tuple[str, ...] = field(default=(), kw_only=True)
    justification: Literal["asserted", "reviewed"] = field(default="asserted", kw_only=True)
    grammar_version: int = field(default=1, kw_only=True)
    provenance: tuple[ClaimProvenance, ...] = field(default=(), kw_only=True)

    def __post_init__(self) -> None:
        if not isinstance(self.evidence, tuple) or any(
            not isinstance(item, ClaimEvidence) for item in self.evidence
        ):
            raise ValueError("Portable evidence must be an immutable typed tuple")
        self.with_evidence(tuple(item.at_path(item.source_key[1]) for item in self.evidence))

    def with_evidence(self, evidence: tuple[ConstraintEvidence, ...]) -> ConstraintClaim:
        """Restore the grammar payload without promoting its provenance to a proof."""
        return ConstraintClaim(
            self.call_site_id,
            self.predicate,
            self.dependencies,
            self.semantics,
            evidence,
            self.assumptions,
            self.justification,
            self.grammar_version,
            provenance=self.provenance,
        )


@dataclass(frozen=True)
class ClaimRecord:
    caller: str
    description: str
    source: str
    claim: PortableClaim
    site: ClaimSiteHint

    def __post_init__(self) -> None:
        if not isinstance(self.source, str) or not self.source.strip():
            raise ValueError("Claim records require producer attribution")
        if self.caller != self.site.caller:
            raise ValueError("Claim owner and site hint disagree")


@dataclass(frozen=True)
class ConstraintClaims:
    claims: tuple[ClaimRecord, ...]
    format: Literal["trailmark.constraint_claims"] = field(
        default="trailmark.constraint_claims", kw_only=True
    )
    claims_version: Literal[1] = field(default=1, kw_only=True)
    grammar_version: Literal[1] = field(default=1, kw_only=True)

    def __post_init__(self) -> None:
        if self.format != "trailmark.constraint_claims":
            raise ValueError("Unknown constraint claim format")
        if type(self.claims_version) is not int or self.claims_version != 1:
            raise ValueError("Unsupported constraint claims_version")
        if type(self.grammar_version) is not int or self.grammar_version != 1:
            raise ValueError("Unsupported constraint grammar_version")
        if not isinstance(self.claims, tuple) or any(
            not isinstance(item, ClaimRecord) for item in self.claims
        ):
            raise ValueError("Claim records must be an immutable typed tuple")


@dataclass(frozen=True)
class StaleClaim:
    record: ClaimRecord
    stale_reasons: tuple[str, ...]


@dataclass(frozen=True)
class OrphanedClaim:
    record: ClaimRecord
    candidates: tuple[CallSite, ...]


@dataclass(frozen=True)
class ClaimImportReport:
    imported: int
    duplicates: int
    stale: tuple[StaleClaim, ...]
    orphaned: tuple[OrphanedClaim, ...]
