"""Source facts retained by parsers and immutable results of a bounded error trace."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from trailmark.models.edges import EdgeConfidence
from trailmark.models.exception_support import exception_support_for
from trailmark.models.nodes import SourceLocation

RESULT_LANGUAGES = frozenset(
    {"go", "rust", "zig", "swift", "cairo", "sway", "move", "aiken", "c", "cpp", "objc", "bash"}
)
SCHEMA_LANGUAGES = frozenset({"thrift", "graphql", "proto"})
FORMAL_LANGUAGES = frozenset({"dafny", "fstar", "rocq", "whyml", "tlaplus", "tamarin", "proverif"})


def trace_language(language: str) -> str:
    """Use the public registry spelling for all graph and call-site comparisons."""
    return "c_sharp" if language == "csharp" else language


@dataclass(frozen=True)
class ErrorSignal:
    """A source operation outside the ordinary throw and return mechanisms."""

    location: SourceLocation
    action: str
    expression: str | None = None
    outcome: str | None = None
    confidence: EdgeConfidence = EdgeConfidence.INFERRED
    error_type: str | None = None


@dataclass(frozen=True)
class ErrorReturn:
    location: SourceLocation
    index: int
    expression: str


@dataclass(frozen=True)
class ResultUse:
    """A null index matches any Go result or the thrown error from a Swift call."""

    call: SourceLocation
    index: int | None
    action: Literal[
        "forward",
        "wrap",
        "discard",
        "consume",
        "replace",
        "unknown",
        "go",
        "defer",
        "panic",
        "optional",
        "forced",
        "tested",
    ]
    location: SourceLocation
    output: int | None = None
    check: SourceLocation | None = None
    expression: str | None = None


@dataclass(frozen=True)
class HandlerExit:
    """A simple exit of a catch, finally or PHP callback."""

    block: SourceLocation
    action: Literal[
        "fallthrough", "return", "false", "throw", "rethrow", "exit", "unknown", "recover"
    ]
    location: SourceLocation
    protected_region: SourceLocation | None = None
    body: SourceLocation | None = None
    match: Literal["typed", "all", "filtered", "unknown"] = "typed"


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

    language: str
    returns: tuple[ErrorReturn, ...] = ()
    uses: tuple[ResultUse, ...] = ()
    exits: tuple[HandlerExit, ...] = ()
    diagnostics: tuple[Diagnostic, ...] = ()
    namespace: str = ""
    imports: tuple[tuple[str, str], ...] = ()
    gaps: tuple[str, ...] = ()
    signals: tuple[ErrorSignal, ...] = ()
    execution: Literal["call", "async", "generator"] = "call"
    awaited: tuple[SourceLocation, ...] = ()
    protected_calls: tuple[tuple[SourceLocation, SourceLocation], ...] = ()

    def __post_init__(self) -> None:
        if exception_support_for(self.language).events == "unverified":
            raise ValueError("Unknown error evidence language")
        if self.language not in RESULT_LANGUAGES and (self.returns or self.uses):
            raise ValueError("Unsupported error result language")
        if self.language != "php" and self.diagnostics:
            raise ValueError("Diagnostic evidence requires PHP")
        if self.language != "lua" and self.protected_calls:
            raise ValueError("Protected callback evidence requires Lua")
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
    address: int | None = None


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
