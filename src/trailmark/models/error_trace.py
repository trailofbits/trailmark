"""Source facts retained by parsers and immutable results of a bounded error trace."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from trailmark.models.edges import EdgeConfidence
from trailmark.models.nodes import SourceLocation


@dataclass(frozen=True)
class ErrorReturn:
    location: SourceLocation
    index: int
    expression: str


@dataclass(frozen=True)
class ResultUse:
    """How a caller consumes one result. None matches all results of the call."""

    call: SourceLocation
    index: int | None
    action: Literal["forward", "wrap", "discard", "consume", "replace", "unknown", "go", "defer"]
    location: SourceLocation
    output: int | None = None
    check: SourceLocation | None = None
    expression: str | None = None


@dataclass(frozen=True)
class HandlerExit:
    """A simple exit of a catch, finally or PHP callback."""

    block: SourceLocation
    action: Literal["fallthrough", "return", "false", "throw", "rethrow", "exit", "unknown"]
    location: SourceLocation


@dataclass(frozen=True)
class Diagnostic:
    location: SourceLocation
    severity: str
    registration: SourceLocation | None = None
    callback: SourceLocation | None = None
    name: str | None = None
    state: Literal["ambient", "local", "default", "unknown"] = "ambient"


@dataclass(frozen=True)
class ErrorEvidence:
    """Syntax facts keyed by owning declaration. Locations survive root ID remapping."""

    language: Literal["go", "java", "php"]
    returns: tuple[ErrorReturn, ...] = ()
    uses: tuple[ResultUse, ...] = ()
    exits: tuple[HandlerExit, ...] = ()
    diagnostics: tuple[Diagnostic, ...] = ()
    namespace: str = ""
    imports: tuple[tuple[str, str], ...] = ()
    gaps: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.language != "go" and (self.returns or self.uses):
            raise ValueError("Error result evidence requires Go")
        if self.language != "php" and self.diagnostics:
            raise ValueError("Diagnostic evidence requires PHP")
        if any(r.index < 0 for r in self.returns) or any(
            index is not None and index < 0
            for use in self.uses
            for index in (use.index, use.output)
        ):
            raise ValueError("Negative error result index")
        for use in self.uses:
            if (use.action in {"forward", "wrap", "replace"}) != (use.output is not None):
                raise ValueError("Error transfer requires an output position")


@dataclass(frozen=True)
class ErrorStep:
    node_id: str
    location: SourceLocation
    action: str
    confidence: EdgeConfidence
    call_site_id: str | None = None
    expression: str | None = None
    error_type: str | None = None
    result_index: int | None = None
    severity: str | None = None


@dataclass(frozen=True)
class ErrorPath:
    origin: int
    steps: tuple[ErrorStep, ...]
    outcome: str


@dataclass(frozen=True)
class ErrorCandidate:
    target_id: str
    caller_id: str
    call_site_id: str
    location: SourceLocation
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class ErrorTrace:
    node_id: str
    origins: tuple[ErrorStep, ...]
    paths: tuple[ErrorPath, ...]
    candidates: tuple[ErrorCandidate, ...]
    gaps: tuple[str, ...]
    truncated: bool
