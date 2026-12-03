"""Versioned constraint claims and source occurrences, independent of inference."""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from functools import cached_property, lru_cache
from pathlib import PurePosixPath
from typing import Literal

from trailmark.models.nodes import SourceLocation

type ConstraintUnit = Literal["bytes", "codepoints", "utf16_code_units", "elements"]
type ConstraintSort = Literal["bytes", "text", "integer", "real", "boolean", "null"]
type ConstraintOperation = Literal[
    "type", "equals", "one_of", "range", "length", "prefix", "suffix", "charset", "contains"
]
type ConstraintDecision = Literal["yes", "no", "unknown"]


def _named(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


_DIGEST = re.compile("[0-9a-f]{64}")


def validate_digest(value: str) -> None:
    if not isinstance(value, str) or _DIGEST.fullmatch(value) is None:
        raise ValueError("Expected a lowercase SHA-256 digest")


def _source_span(location: SourceLocation) -> None:
    if (
        not isinstance(location, SourceLocation)
        or not _named(location.file_path)
        or type(location.start_line) is not int
        or type(location.end_line) is not int
        or location.start_line < 1
        or location.end_line < location.start_line
        or location.start_col is not None
        and (type(location.start_col) is not int or location.start_col < 0)
        or location.end_col is not None
        and (type(location.end_col) is not int or location.end_col < 0)
        or location.start_line == location.end_line
        and location.start_col is not None
        and location.end_col is not None
        and location.end_col < location.start_col
    ):
        raise ValueError("Invalid source evidence span")


@dataclass(frozen=True)
class ConstraintLiteral:
    """A typed constant; byte values use lowercase hexadecimal, never implicit UTF-8."""

    sort: ConstraintSort
    value: str | int | float | bool | None

    def __post_init__(self) -> None:
        expected = {
            "bytes": str,
            "text": str,
            "integer": int,
            "real": float,
            "boolean": bool,
            "null": type(None),
        }
        if self.sort not in expected or type(self.value) is not expected[self.sort]:
            raise ValueError("Constraint literal has an invalid sort or value")
        if (
            self.sort == "bytes"
            and isinstance(self.value, str)
            and (len(self.value) % 2 or any(c not in "0123456789abcdef" for c in self.value))
        ):
            raise ValueError("Byte literals require lowercase hexadecimal")
        if isinstance(self.value, float) and not math.isfinite(self.value):
            raise ValueError("Constraint real values must be finite")


@dataclass(frozen=True)
class ConstraintSlice:
    """A nonnegative, half-open, clamped slice in explicitly named units."""

    start: int
    stop: int | None
    unit: ConstraintUnit

    def __post_init__(self) -> None:
        if (
            type(self.start) is not int
            or self.start < 0
            or self.stop is not None
            and (type(self.stop) is not int or self.stop < self.start)
        ):
            raise ValueError("Constraint slices require ordered nonnegative bounds")
        if self.unit not in {"bytes", "codepoints", "utf16_code_units", "elements"}:
            raise ValueError("Unknown constraint slice unit")


@dataclass(frozen=True)
class ArgumentRef:
    """An argument's source-order index, or the explicit receiver, at one call site."""

    index: int | None = None
    receiver: bool = False
    slices: tuple[ConstraintSlice, ...] = ()

    def __post_init__(self) -> None:
        if type(self.receiver) is not bool or (
            self.receiver
            and self.index is not None
            or not self.receiver
            and (type(self.index) is not int or self.index < 0)
        ):
            raise ValueError("Select one argument index or the receiver")
        if not isinstance(self.slices, tuple) or any(
            not isinstance(item, ConstraintSlice) for item in self.slices
        ):
            raise ValueError("Constraint slices must be an immutable tuple")


@dataclass(frozen=True)
class ParameterRef:
    """A callee parameter in a summary, never a source operand in a stored claim."""

    parameter: int
    slices: tuple[ConstraintSlice, ...] = ()

    def __post_init__(self) -> None:
        if (
            type(self.parameter) is not int
            or self.parameter < 0
            or not isinstance(self.slices, tuple)
            or any(not isinstance(item, ConstraintSlice) for item in self.slices)
        ):
            raise ValueError("Invalid summary parameter")


@dataclass(frozen=True)
class ConstraintPredicate:
    """A predicate over one subject, without executing source code or regular expressions.

    Ranges and two-value lengths have inclusive bounds. Character sets constrain
    every element, so the empty sequence satisfies a charset predicate.
    """

    subject: ArgumentRef | ParameterRef
    operation: ConstraintOperation
    values: tuple[ConstraintLiteral, ...]
    unit: ConstraintUnit | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.subject, (ArgumentRef, ParameterRef))
            or not isinstance(self.values, tuple)
            or any(not isinstance(item, ConstraintLiteral) for item in self.values)
        ):
            raise ValueError("Invalid constraint subject or operands")
        if self.operation not in _PREDICATE_ARITIES:
            raise ValueError("Invalid constraint operation or operand count")
        arities = _PREDICATE_ARITIES[self.operation]
        if not self.values or (arities and len(self.values) not in arities):
            raise ValueError("Invalid constraint operation or operand count")
        if len({item.sort for item in self.values}) != 1:
            raise ValueError("Constraint operands must have one sort")
        for validate in _PREDICATE_VALIDATORS[self.operation]:
            validate(self)
        _validate_predicate_units(self)
        _validate_sliced_predicate(self)


def _validate_type_predicate(predicate: ConstraintPredicate) -> None:
    value = predicate.values[0]
    if value.sort != "text" or value.value not in {
        "bytes",
        "text",
        "integer",
        "real",
        "boolean",
        "null",
        "sequence",
        "mapping",
    }:
        raise ValueError("Unknown constrained type")


def _validate_bounds(predicate: ConstraintPredicate) -> None:
    sort = predicate.values[0].sort
    allowed = {"integer"} if predicate.operation == "length" else {"integer", "real"}
    if sort not in allowed:
        raise ValueError("Bounds require numeric operands")
    bounds = [item.value for item in predicate.values if isinstance(item.value, (int, float))]
    if len(bounds) == 2 and bounds[0] > bounds[1]:
        raise ValueError("Constraint bounds are reversed")
    if predicate.operation == "length" and any(value < 0 for value in bounds):
        raise ValueError("Lengths cannot be negative")


def _validate_sequence_predicate(predicate: ConstraintPredicate) -> None:
    sort = predicate.values[0].sort
    if sort not in {"bytes", "text"}:
        raise ValueError("Sequence predicates require byte or text operands")
    if predicate.unit != {"bytes": "bytes", "text": "codepoints"}[sort]:
        raise ValueError("Sequence literal and predicate units differ")


def _validate_contains(predicate: ConstraintPredicate) -> None:
    if not predicate.values[0].value:
        raise ValueError("Contains requires a nonempty literal")


def _validate_predicate_units(predicate: ConstraintPredicate) -> None:
    needs_unit = predicate.operation in {"length", "prefix", "suffix", "charset", "contains"}
    slice_units = {item.unit for item in predicate.subject.slices}
    if len(slice_units) > 1 or (slice_units and needs_unit and slice_units != {predicate.unit}):
        raise ValueError("Constraint slice and predicate units differ")
    if needs_unit and predicate.unit not in {"bytes", "codepoints", "utf16_code_units", "elements"}:
        raise ValueError("Sequence predicates require an explicit unit")
    if not needs_unit and predicate.unit is not None:
        raise ValueError("This predicate does not take a unit")


def _validate_sliced_predicate(predicate: ConstraintPredicate) -> None:
    if not predicate.subject.slices:
        return
    unit = predicate.subject.slices[0].unit
    sort = {"bytes": "bytes", "codepoints": "text", "utf16_code_units": "text"}.get(unit)
    if predicate.operation == "range":
        raise ValueError("Numeric ranges cannot constrain a sequence slice")
    if predicate.operation in {"equals", "one_of"} and predicate.values[0].sort != sort:
        raise ValueError("Constraint literal sort cannot describe this sequence slice")
    if predicate.operation == "type" and predicate.values[0].value not in {sort, "sequence"}:
        raise ValueError("Constrained type cannot describe this sequence slice")


_PREDICATE_ARITIES = {
    "type": (1,),
    "equals": (1,),
    "one_of": (),
    "range": (2,),
    "length": (1, 2),
    "prefix": (1,),
    "suffix": (1,),
    "charset": (1,),
    "contains": (1,),
}
_PREDICATE_VALIDATORS = {
    "type": (_validate_type_predicate,),
    "equals": (),
    "one_of": (),
    "range": (_validate_bounds,),
    "length": (_validate_bounds,),
    "prefix": (_validate_sequence_predicate,),
    "suffix": (_validate_sequence_predicate,),
    "charset": (_validate_sequence_predicate,),
    "contains": (_validate_sequence_predicate, _validate_contains),
}


@dataclass(frozen=True)
class ParameterForward:
    """An attestation that a whole source argument carries a caller parameter unchanged."""

    argument: ArgumentRef
    parameter: int

    def __post_init__(self) -> None:
        if (
            not isinstance(self.argument, ArgumentRef)
            or self.argument.receiver
            or self.argument.slices
        ):
            raise ValueError("Pass-through claims require a whole source argument")
        if type(self.parameter) is not int or self.parameter < 0:
            raise ValueError("Unknown forwarding caller parameter index")


@dataclass(frozen=True)
class ConstraintBoolean:
    """Boolean composition; alternatives remain separate rather than intersecting callers."""

    operation: Literal["true", "false", "and", "or", "not"]
    terms: tuple[ConstraintExpr, ...] = ()

    def __post_init__(self) -> None:
        if (
            self.operation not in {"true", "false", "and", "or", "not"}
            or not isinstance(self.terms, tuple)
            or any(
                not isinstance(term, (ConstraintPredicate, ConstraintBoolean, ParameterForward))
                for term in self.terms
            )
        ):
            raise ValueError("Invalid constraint composition")
        if (
            self.operation in {"true", "false"}
            and self.terms
            or self.operation == "not"
            and len(self.terms) != 1
            or self.operation in {"and", "or"}
            and not self.terms
        ):
            raise ValueError("Invalid Boolean constraint arity")


type ConstraintExpr = ConstraintPredicate | ConstraintBoolean | ParameterForward


def _source_text(text: str, raw: str | None) -> None:
    if not isinstance(text, str):
        raise ValueError("Source display text must be a string")
    if raw is None:
        return
    if not isinstance(raw, str):
        raise ValueError("Source bytes must be lowercase hexadecimal")
    try:
        data = bytes.fromhex(raw)
    except ValueError as error:
        raise ValueError("Source bytes must be lowercase hexadecimal") from error
    if data.hex() != raw or data.decode(errors="backslashreplace") != text:
        raise ValueError("Source bytes must match the escaped display text")


@dataclass(frozen=True)
class CallArgument:
    """An observed operand; its source index does not assert a formal parameter binding."""

    index: int
    expression: str
    location: SourceLocation
    kind: Literal["positional", "named", "unpacked", "implicit"] = "positional"
    name: str | None = None
    expression_bytes: str | None = None

    def __post_init__(self) -> None:
        _source_span(self.location)
        _source_text(self.expression, self.expression_bytes)
        if (
            type(self.index) is not int
            or self.index < 0
            or self.kind not in {"positional", "named", "unpacked", "implicit"}
        ):
            raise ValueError("Invalid call argument")
        if not self.expression or (
            not _named(self.name) if self.kind == "named" else self.name is not None
        ):
            raise ValueError("Call arguments require expressions and consistent labels")


@dataclass(frozen=True)
class CallSite:
    """One source call occurrence. Target bindings are queried from located graph edges."""

    caller_id: str
    language: str
    location: SourceLocation
    source_sha256: str
    syntax: str
    arguments: tuple[CallArgument, ...] = ()
    receiver: CallArgument | None = None
    execution: Literal["call", "deferred", "unknown"] = "call"
    gaps: tuple[str, ...] = ()
    syntax_bytes: str | None = None
    source_key: tuple[str, str] = field(kw_only=True)

    def __post_init__(self) -> None:
        _source_span(self.location)
        _source_text(self.syntax, self.syntax_bytes)
        validate_digest(self.source_sha256)
        _validate_source_key(self.source_key)
        if (
            not _named(self.caller_id)
            or not _named(self.language)
            or self.execution not in {"call", "deferred", "unknown"}
        ):
            raise ValueError("Invalid call-site owner, language, or execution")
        if (
            not isinstance(self.arguments, tuple)
            or any(
                not isinstance(argument, CallArgument) or argument.index != index
                for index, argument in enumerate(self.arguments)
            )
            or self.receiver is not None
            and not isinstance(self.receiver, CallArgument)
            or not isinstance(self.gaps, tuple)
            or any(not _named(gap) for gap in self.gaps)
            or len(set(self.gaps)) != len(self.gaps)
        ):
            raise ValueError("Call arguments require contiguous source-order indices")

    @cached_property
    def id(self) -> str:
        caller = self.caller_id.removeprefix(f"{self.source_key[0]}::")
        caller = caller.partition(":")[2] or caller
        prefix, suffix = _site_id_parts(caller, self.language, self.source_key, self.source_sha256)
        span = self.location
        start_col = "null" if span.start_col is None else str(span.start_col)
        end_col = "null" if span.end_col is None else str(span.end_col)
        location = f"[{span.start_line}, {span.end_line}, {start_col}, {end_col}]"
        return "call:" + hashlib.sha256(prefix + location.encode("ascii") + suffix).hexdigest()[:24]


@lru_cache(maxsize=128)
def _site_id_parts(
    caller: str, language: str, source_key: tuple[str, str], digest: str
) -> tuple[bytes, bytes]:
    # Serialize the invariant fields once for adjacent calls in the same function.
    # The location is the sole array inserted between these JSON fragments.
    # Keep keys in canonical sorted order so existing call-site IDs remain stable.
    template = json.dumps(
        {
            "caller": caller,
            "language": language,
            "location": [],
            "source_key": source_key,
            "source_sha256": digest,
        },
    ).encode()
    before, _, after = template.partition(b', "location": [], ')
    return before + b', "location": ', b", " + after


def _validate_source_key(key: tuple[str, str]) -> None:
    if not isinstance(key, tuple) or len(key) != 2 or any(not _named(part) for part in key):
        raise ValueError("Call-site source key requires a root name and relative file")
    _validate_key_parts(*key)


@lru_cache(maxsize=128)
def _validate_key_parts(root: str, path: str) -> None:
    relative = PurePosixPath(path)
    if ":" in root or relative.is_absolute() or ".." in relative.parts or path == ".":
        raise ValueError("Call-site source key must be relative to its named root")
    if relative.as_posix() != path:
        raise ValueError("Call-site source key must use a normalized relative path")


@dataclass(frozen=True)
class ParameterBinding:
    """Source signature binding mode, without asserting runtime dispatch."""

    name: str
    kind: Literal[
        "positional_only",
        "positional_or_keyword",
        "keyword_only",
        "var_positional",
        "var_keyword",
        "unknown",
    ]
    value_preserving: bool = False

    def __post_init__(self) -> None:
        if type(self.value_preserving) is not bool:
            raise ValueError("Value preservation must be a Boolean")
        if not _named(self.name) or self.kind not in {
            "positional_only",
            "positional_or_keyword",
            "keyword_only",
            "var_positional",
            "var_keyword",
            "unknown",
        }:
            raise ValueError("Invalid parameter binding mode")


@dataclass(frozen=True)
class ConstraintEvidence:
    location: SourceLocation
    source_sha256: str

    def __post_init__(self) -> None:
        _source_span(self.location)
        validate_digest(self.source_sha256)


@dataclass(frozen=True)
class ClaimDependencies:
    """Portable digests of a source occurrence, its bindings and involved signatures."""

    call_site: str
    bindings: str
    signatures: str

    def __post_init__(self) -> None:
        for value in (self.call_site, self.bindings, self.signatures):
            validate_digest(value)


@dataclass(frozen=True)
class ClaimProvenance:
    """The original producer and attestation retained when importing a claim."""

    source: str
    justification: Literal["asserted", "reviewed"]

    def __post_init__(self) -> None:
        if not _named(self.source) or self.justification not in {"asserted", "reviewed"}:
            raise ValueError("Invalid imported claim provenance")


@dataclass(frozen=True)
class ConstraintClaim:
    """A source-bound assertion. Reviewed is an attestation, never a machine proof."""

    call_site_id: str
    predicate: ConstraintExpr
    dependencies: ClaimDependencies
    semantics: str
    evidence: tuple[ConstraintEvidence, ...]
    assumptions: tuple[str, ...] = ()
    justification: Literal["asserted", "reviewed"] = "asserted"
    grammar_version: int = 1
    provenance: tuple[ClaimProvenance, ...] = field(default=(), kw_only=True)

    def __post_init__(self) -> None:
        if not isinstance(self.dependencies, ClaimDependencies):
            raise ValueError("Invalid constraint claim")
        _validate_claim_metadata(self)
        _validate_claim_evidence(self.evidence)
        _validate_claim_assumptions(self.assumptions)
        if not isinstance(self.provenance, tuple) or any(
            not isinstance(item, ClaimProvenance) for item in self.provenance
        ):
            raise ValueError("Claim provenance must be an immutable typed tuple")


def _validate_claim_metadata(claim: ConstraintClaim) -> None:
    if (
        not _named(claim.call_site_id)
        or re.fullmatch(r"call:[0-9a-f]{24}", claim.call_site_id) is None
    ):
        raise ValueError("Constraint claims require a source occurrence ID")
    if not _named(claim.semantics) or claim.justification not in {"asserted", "reviewed"}:
        raise ValueError("Invalid constraint claim semantics or justification")
    if type(claim.grammar_version) is not int or claim.grammar_version != 1:
        raise ValueError("Invalid constraint claim grammar version")
    if not isinstance(claim.predicate, (ConstraintPredicate, ConstraintBoolean, ParameterForward)):
        raise ValueError("Invalid constraint claim predicate")


def _validate_claim_evidence(evidence: tuple[ConstraintEvidence, ...]) -> None:
    if not isinstance(evidence, tuple) or not evidence:
        raise ValueError("Constraint evidence must be immutable and nonempty")
    if any(not isinstance(item, ConstraintEvidence) for item in evidence):
        raise ValueError("Constraint evidence requires typed source spans")


def _validate_claim_assumptions(assumptions: tuple[str, ...]) -> None:
    if not isinstance(assumptions, tuple):
        raise ValueError("Constraint assumptions must be immutable")
    if any(not _named(item) for item in assumptions) or len(set(assumptions)) != len(assumptions):
        raise ValueError("Constraint assumptions must be nonempty and distinct")


@dataclass(frozen=True)
class ForwardedSummary:
    """A flat upstream receipt that avoids expanding shared wrapper graphs into trees."""

    node_id: str
    parameter: int
    predicate: ConstraintExpr
    status: Literal["conditional", "unknown"]
    gaps: tuple[str, ...]
    assumptions: tuple[str, ...] = field(default=(), kw_only=True)
    semantics: tuple[str, ...] = field(default=(), kw_only=True)
    call_site_ids: tuple[str, ...] = field(default=(), kw_only=True)
    unblock: tuple[str, ...] = field(default=(), kw_only=True)


@dataclass(frozen=True)
class SiteContribution:
    """One observed incoming route and the assumptions needed to summarize it."""

    call_site_id: str | None
    caller_id: str
    location: SourceLocation | None
    status: Literal["conditional", "unknown"]
    predicate: ConstraintExpr
    gaps: tuple[str, ...] = field(default=(), kw_only=True)
    unblock: tuple[str, ...] = field(default=(), kw_only=True)
    claims: tuple[ConstraintClaim, ...] = field(default=(), kw_only=True)
    forwarded: tuple[ForwardedSummary, ...] = field(default=(), kw_only=True)


@dataclass(frozen=True)
class ConstraintSummary:
    node_id: str
    parameter: int
    predicate: ConstraintExpr
    assumptions: tuple[str, ...]
    gaps: tuple[str, ...]
    call_site_ids: tuple[str, ...]
    semantics: tuple[str, ...]
    status: Literal["conditional", "unknown"]
    sites: tuple[SiteContribution, ...] = field(default=(), kw_only=True)
    unblock: tuple[str, ...] = field(default=(), kw_only=True)


def validate_parameter_predicate(predicate: ConstraintExpr, parameter: int) -> None:
    """Reject foreign operands and bound all supplied predicate nesting."""
    pending = [(predicate, 0)]
    while pending:
        expression, depth = pending.pop()
        if depth > 128:
            raise ValueError("Precondition predicate nesting exceeds 128")
        if isinstance(expression, ConstraintBoolean):
            pending.extend((term, depth + 1) for term in expression.terms)
            continue
        if (
            not isinstance(expression, ConstraintPredicate)
            or not isinstance(expression.subject, ParameterRef)
            or expression.subject.parameter != parameter
        ):
            raise ValueError("Predicate must use the selected callee parameter")


def validate_summary_options(assumptions: tuple[str, ...], max_depth: int) -> None:
    """Validate bounded traversal and explicit assumptions for every summary surface."""
    if type(max_depth) is not int or not 0 <= max_depth <= 32:
        raise ValueError("Constraint max_depth must be an integer from 0 through 32")
    if (
        not isinstance(assumptions, tuple)
        or any(not isinstance(value, str) or not value.strip() for value in assumptions)
        or len(set(assumptions)) != len(assumptions)
    ):
        raise ValueError("Summary assumptions must be distinct nonempty names")


@dataclass(frozen=True)
class ConstraintRequirement:
    """A typed input policy tied to one saved declaration signature."""

    parameter: int
    predicate: ConstraintExpr
    signature_sha256: str
    semantics: str
    assumptions: tuple[str, ...] = field(default=(), kw_only=True)
    grammar_version: int = field(default=1, kw_only=True)

    def __post_init__(self) -> None:
        if type(self.parameter) is not int or self.parameter < 0:
            raise ValueError("Unknown precondition parameter index")
        if not _named(self.semantics):
            raise ValueError("Precondition semantics must be nonempty")
        if type(self.grammar_version) is not int or self.grammar_version != 1:
            raise ValueError("Invalid precondition grammar version")
        validate_digest(self.signature_sha256)
        _validate_claim_assumptions(self.assumptions)
        validate_parameter_predicate(self.predicate, self.parameter)


@dataclass(frozen=True)
class SiteEntailment:
    contribution: SiteContribution
    result: ConstraintDecision


@dataclass(frozen=True)
class ConstraintEntailment:
    result: ConstraintDecision
    summary: ConstraintSummary
    sites: tuple[SiteEntailment, ...]


@dataclass(frozen=True)
class PreconditionCheck:
    description: str
    source: str
    requirement: ConstraintRequirement
    status: Literal["yes", "no", "unknown", "stale"]
    entailment: ConstraintEntailment | None
    gaps: tuple[str, ...] = field(default=(), kw_only=True)
