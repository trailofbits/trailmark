"""Bounded, source-mapped syntactic profiles, without evaluating build conditions."""

from __future__ import annotations

import itertools
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass

_DEFINED = re.compile(rb"(!?)\s*defined\s*(?:\(\s*(\w+)\s*\)|(\w+))\Z")
CONDITIONAL = re.compile(rb"\s*#\s*(if|ifdef|ifndef|else|elif|elifdef|elifndef|endif)\b")
_OPEN = frozenset({b"if", b"ifdef", b"ifndef"})
LIMIT = 64
type Directive = tuple[int, int, bytes, tuple[str, bool]]


@dataclass(frozen=True)
class SourceProfile:
    """One assignment's physical bytes and spans excluded from later reparses."""

    source: bytes
    evidence: str
    complete: bool
    excluded: tuple[tuple[int, int], ...]


def condition(text: bytes, directive: bytes) -> tuple[str, bool]:
    """Correlate repeated predicates, including negated defined tests."""
    expression = text.split(directive, 1)[1].strip()
    if directive in {b"ifdef", b"ifndef", b"elifdef", b"elifndef"}:
        return f"defined({expression.decode(errors='replace')})", directive in {
            b"ifdef",
            b"elifdef",
        }
    match = _DEFINED.fullmatch(expression)
    if match:
        name = (match[2] or match[3]).decode(errors="replace")
        return f"defined({name})", not bool(match[1])
    return " ".join(expression.decode(errors="replace").split()), True


def _assignments(names: list[str]) -> Iterator[tuple[bool, ...]]:
    if len(names) <= 6:
        yield from itertools.product((False, True), repeat=len(names))
        return
    yield tuple(False for _ in names)
    yield tuple(True for _ in names)
    yield from (tuple(i == selected for i in range(len(names))) for selected in range(len(names)))
    yield from (tuple(i != selected for i in range(len(names))) for selected in range(len(names)))


def _selected(expression: str, positive: bool, profile: dict[str, bool]) -> bool:
    return (expression == "1" or profile.get(expression, False)) == positive


def _excluded(
    source: bytes, directives: Sequence[Directive], profile: dict[str, bool]
) -> tuple[tuple[int, int], ...] | None:
    spans: list[tuple[int, int]] = []
    stack: list[tuple[bool, bool]] = []
    active, previous = True, 0
    for start, end, kind, (expression, positive) in directives:
        if not active:
            spans.append((previous, start))
        spans.append((start, end))
        selected = _selected(expression, positive, profile)
        if kind in _OPEN:
            stack.append((active, selected))
            active = active and selected
        elif not stack:
            return None
        elif kind == b"endif":
            active, _ = stack.pop()
        else:
            parent, taken = stack[-1]
            selected = not taken if kind == b"else" else selected and not taken
            active = parent and selected
            stack[-1] = (parent, taken or selected)
        previous = end
    if stack:
        return None
    if not active:
        spans.append((previous, len(source)))
    return tuple(spans)


def profile_views(source: bytes, directives: Sequence[Directive]) -> Iterator[SourceProfile]:
    """Yield at most 64 distinct views, retaining every byte offset and newline."""
    if not directives:
        return
    names = sorted({item[3][0] for item in directives} - {"", "0", "1"})
    seen: set[bytes] = set()
    for values in itertools.islice(_assignments(names), LIMIT):
        profile = dict(zip(names, values, strict=True))
        spans = _excluded(source, directives, profile)
        if spans is None:
            continue
        masked = bytearray(source)
        for start, end in spans:
            for index in range(start, end):
                if masked[index] not in (10, 13):
                    masked[index] = 32
        view = bytes(masked)
        if view in seen:
            continue
        seen.add(view)
        evidence = "; ".join(f"{name}={str(profile[name]).lower()}" for name in names)
        yield SourceProfile(view, evidence, len(names) <= 6, spans)
