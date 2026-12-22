"""Annotations, entrypoint tags, and asset values for the code graph."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from trailmark.models.constraints import ConstraintClaim, ConstraintRequirement
from trailmark.models.nodes import SourceLocation


class AnnotationKind(Enum):
    """Categories of semantic annotations on code units."""

    ASSUMPTION = "assumption"
    PRECONDITION = "precondition"
    POSTCONDITION = "postcondition"
    INVARIANT = "invariant"
    BLAST_RADIUS = "blast_radius"
    PRIVILEGE_BOUNDARY = "privilege_boundary"
    TAINT_PROPAGATION = "taint_propagation"
    FINDING = "finding"
    AUDIT_NOTE = "audit_note"
    CONSTRAINT = "constraint"


@dataclass(frozen=True)
class Annotation:
    """A semantic annotation attached to a code unit."""

    kind: AnnotationKind
    description: str
    source: str
    constraint: ConstraintClaim | None = None
    requirement: ConstraintRequirement | None = field(default=None, kw_only=True)
    location: SourceLocation | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if self.location is not None and not isinstance(self.location, SourceLocation):
            raise ValueError("Annotation location must be a SourceLocation")
        if self.constraint is not None and not isinstance(self.constraint, ConstraintClaim):
            raise ValueError("Constraint payload must be a ConstraintClaim")
        if (self.kind == AnnotationKind.CONSTRAINT) != (self.constraint is not None):
            raise ValueError("Constraint annotations require a typed constraint payload")
        if self.requirement is not None:
            if not isinstance(self.requirement, ConstraintRequirement):
                raise ValueError("Precondition payload must be a ConstraintRequirement")
            if self.kind != AnnotationKind.PRECONDITION:
                raise ValueError("Typed requirements are allowed only on preconditions")


class AssetValue(Enum):
    """Relative value of data flowing through a code unit."""

    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class TrustLevel(Enum):
    """Trust level of data flowing through an entrypoint."""

    UNTRUSTED_EXTERNAL = "untrusted_external"
    SEMI_TRUSTED_EXTERNAL = "semi_trusted_external"
    TRUSTED_INTERNAL = "trusted_internal"


class EntrypointKind(Enum):
    """How external data enters the system."""

    USER_INPUT = "user_input"
    API = "api"
    DATABASE = "database"
    FILE_SYSTEM = "file_system"
    THIRD_PARTY = "third_party"


@dataclass(frozen=True)
class EntrypointTag:
    """Tags a code unit as an entrypoint for external data."""

    kind: EntrypointKind
    trust_level: TrustLevel = TrustLevel.UNTRUSTED_EXTERNAL
    description: str | None = None
    asset_value: AssetValue = AssetValue.LOW
