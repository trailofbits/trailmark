"""Edge types for the code graph."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from trailmark.models._fast_init import fast_init
from trailmark.models.nodes import Attribute, SourceLocation


class EdgeKind(Enum):
    """The kind of relationship between two code units."""

    CALLS = "calls"
    REFERENCES = "references"
    READS = "reads"
    WRITES = "writes"
    INHERITS = "inherits"
    CONTAINS = "contains"
    IMPORTS = "imports"
    IMPLEMENTS = "implements"
    RESOLVES_TO = "resolves_to"
    TYPE_USES = "type_uses"
    SPECIALIZES = "specializes"
    CORRESPONDS_TO = "corresponds_to"


class EdgeConfidence(Enum):
    """How the parser bound the destination, independent of build conditions."""

    CERTAIN = "certain"
    INFERRED = "inferred"
    UNCERTAIN = "uncertain"


@fast_init
@dataclass(frozen=True)
class CodeEdge:
    """A directed edge in the code graph."""

    source_id: str
    target_id: str
    kind: EdgeKind
    confidence: EdgeConfidence = EdgeConfidence.CERTAIN
    location: SourceLocation | None = None
    attributes: tuple[Attribute, ...] = ()

    def _init_fields(
        self,
        source_id: str,
        target_id: str,
        kind: EdgeKind,
        confidence: EdgeConfidence,
        location: SourceLocation | None,
        attributes: tuple[Attribute, ...],
    ) -> None:
        self.__dict__.update(
            {
                "source_id": source_id,
                "target_id": target_id,
                "kind": kind,
                "confidence": confidence,
                "location": location,
                "attributes": attributes,
            }
        )
