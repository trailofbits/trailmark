"""Read-only caller evidence; none of these records attests caller completeness."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from trailmark.models.annotations import EntrypointTag
from trailmark.models.constraints import CallSite
from trailmark.models.edges import CodeEdge
from trailmark.models.entrypoints import EntrypointEvidence

type CallerCandidateReason = Literal["name_match", "dynamic_callee", "dispatch_primitive"]


@dataclass(frozen=True)
class CallerSite:
    """An incoming edge with its source occurrence when the graph retains one."""

    edge: CodeEdge
    call_site_id: str | None
    call_site: CallSite | None


@dataclass(frozen=True)
class CallerCandidate:
    """An unresolved occurrence and the heuristics that made it relevant to review."""

    call_site_id: str
    call_site: CallSite
    reasons: tuple[CallerCandidateReason, ...]


@dataclass(frozen=True)
class CallerInventory:
    """Observed incoming calls, references, candidates and declaration context."""

    node_id: str
    incoming: tuple[CallerSite, ...]
    references: tuple[CodeEdge, ...]
    candidates: tuple[CallerCandidate, ...]
    entrypoint: EntrypointTag | None
    entrypoint_evidence: tuple[EntrypointEvidence, ...] = field(default=(), kw_only=True)
    visibility: str | None = field(default=None, kw_only=True)
