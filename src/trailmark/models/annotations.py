"""Annotations, entrypoint tags, and asset values for the code graph."""

from __future__ import annotations

from dataclasses import KW_ONLY, asdict, dataclass
from enum import Enum
from typing import Literal, get_args

from trailmark.models.constraints import ConstraintClaim, ConstraintRequirement
from trailmark.models.nodes import SourceLocation


class AnnotationKind(Enum):
    """Categories of semantic annotations on code units."""

    ASSUMPTION = "assumption"
    PRECONDITION = "precondition"
    POSTCONDITION = "postcondition"
    INVARIANT = "invariant"
    ASSERTION = "assertion"
    FRAME = "frame"
    TERMINATION = "termination"
    EXCEPTIONAL_CONDITION = "exceptional_condition"
    RECOMMENDATION = "recommendation"
    PLEDGE = "pledge"
    VERIFICATION_BOUNDARY = "verification_boundary"
    CONTRACT_CANDIDATE = "contract_candidate"
    BLAST_RADIUS = "blast_radius"
    PRIVILEGE_BOUNDARY = "privilege_boundary"
    TAINT_PROPAGATION = "taint_propagation"
    FINDING = "finding"
    AUDIT_NOTE = "audit_note"
    CONSTRAINT = "constraint"


ContractScope = Literal["loop", "body", "field", "parameter", "result", "type", "module"]
_CLAUSE_KINDS = frozenset(
    {
        AnnotationKind.ASSUMPTION,
        AnnotationKind.PRECONDITION,
        AnnotationKind.POSTCONDITION,
        AnnotationKind.INVARIANT,
        AnnotationKind.ASSERTION,
        AnnotationKind.FRAME,
        AnnotationKind.TERMINATION,
        AnnotationKind.EXCEPTIONAL_CONDITION,
        AnnotationKind.RECOMMENDATION,
        AnnotationKind.PLEDGE,
        AnnotationKind.VERIFICATION_BOUNDARY,
    }
)


@dataclass(frozen=True)
class Annotation:
    """A semantic annotation attached to a code unit."""

    kind: AnnotationKind
    description: str
    source: str
    constraint: ConstraintClaim | None = None
    _: KW_ONLY
    requirement: ConstraintRequirement | None = None
    location: SourceLocation | None = None
    keyword: str | None = None
    scope: ContractScope | None = None
    enclosing_location: SourceLocation | None = None
    guards: tuple[str, ...] = ()
    possible_kind: AnnotationKind | None = None
    confidence: Literal["uncertain"] | None = None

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
        if self.kind == AnnotationKind.CONTRACT_CANDIDATE:
            if (
                not isinstance(self.possible_kind, AnnotationKind)
                or self.possible_kind not in _CLAUSE_KINDS
                or self.confidence != "uncertain"
            ):
                raise ValueError(
                    "A contract candidate needs a possible clause kind and uncertainty"
                )
        elif self.possible_kind is not None or self.confidence is not None:
            raise ValueError("Only contract candidates carry possible_kind and confidence")
        if self.keyword is not None and (
            not isinstance(self.keyword, str) or not self.keyword.strip()
        ):
            raise ValueError("A clause keyword must be nonempty")
        if self.scope is not None and self.scope not in get_args(ContractScope):
            raise ValueError("Invalid clause scope")
        if not isinstance(self.guards, tuple) or any(
            not isinstance(guard, str) or not guard.strip() for guard in self.guards
        ):
            raise ValueError("Clause guards must be nonempty strings")
        if self.enclosing_location is not None:
            outer, inner = self.enclosing_location, self.location
            if (
                not isinstance(outer, SourceLocation)
                or inner is None
                or outer.file_path != inner.file_path
                or (outer.start_line, outer.start_col or 0)
                > (inner.start_line, inner.start_col or 0)
                or outer.end_line < inner.end_line
                or (
                    outer.end_line == inner.end_line
                    and outer.end_col is not None
                    and (inner.end_col is None or outer.end_col < inner.end_col)
                )
            ):
                raise ValueError("The enclosing location must contain the clause")

    def clause_metadata(self) -> dict[str, object]:
        """Return optional clause details shared by annotation queries and diffs."""
        result: dict[str, object] = {}
        if self.keyword is not None:
            result["keyword"] = self.keyword
        if self.scope is not None:
            result["scope"] = self.scope
        if self.enclosing_location is not None:
            result["enclosing_location"] = asdict(self.enclosing_location)
        if self.guards:
            result["guards"] = list(self.guards)
        if self.possible_kind is not None:
            result.update(possible_kind=self.possible_kind.value, confidence=self.confidence)
        return result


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
