"""Bounded display of typed constraints; rendered text is never an interchange format."""

from __future__ import annotations

import json
from typing import cast

from trailmark.models.constraints import (
    ArgumentRef,
    ConstraintBoolean,
    ConstraintExpr,
    ConstraintLiteral,
    ConstraintPredicate,
    ParameterForward,
    ParameterRef,
)

_CHARSETS = {
    frozenset("0123456789"): "digits",
    frozenset("0123456789abcdef"): "hex_lower",
    frozenset("0123456789ABCDEF"): "hex_upper",
    frozenset("0123456789abcdefABCDEF"): "hex",
    frozenset(chr(value) for value in range(128)): "ascii",
}


class _RenderLimitError(ValueError):
    pass


def _bounded(text: str) -> str:
    if len(text) > 131_072:
        raise _RenderLimitError
    return text


def _join(parts: list[str], separator: str) -> str:
    """Enforce the display budget before allocating the joined string."""
    if sum(map(len, parts)) + len(separator) * max(0, len(parts) - 1) > 131_072:
        raise _RenderLimitError
    return separator.join(parts)


def _literal(value: ConstraintLiteral) -> str:
    if value.sort != "bytes":
        return _bounded(json.dumps(value.value, ensure_ascii=False))
    raw = bytes.fromhex(str(value.value))
    parts = [
        chr(byte) if 32 <= byte < 127 and byte not in {34, 92} else f"\\x{byte:02x}" for byte in raw
    ]
    return _bounded('b"' + _join(parts, "") + '"')


def _subject(subject: ArgumentRef | ParameterRef) -> str:
    if isinstance(subject, ParameterRef):
        result = f"p[{subject.parameter}]"
    else:
        result = "receiver" if subject.receiver else f"arg[{subject.index}]"
    for item in subject.slices:
        stop = "" if item.stop is None else str(item.stop)
        result += f"[{item.start}:{stop}] {item.unit}"
    return _bounded(result)


def _charset(value: ConstraintLiteral) -> str:
    text = (
        bytes.fromhex(str(value.value)).decode("latin1")
        if value.sort == "bytes"
        else str(value.value)
    )
    return _CHARSETS.get(frozenset(text), _literal(value))


def _predicate(predicate: ConstraintPredicate) -> str:
    subject = _subject(predicate.subject)
    values = [_literal(value) for value in predicate.values]
    unit = f" {predicate.unit}" if predicate.unit is not None else ""
    operation = predicate.operation
    if operation == "charset":
        return _bounded(f"{subject} ⊆ {_charset(predicate.values[0])}{unit}")
    if operation == "one_of":
        return _bounded(f"{subject} ∈ {{{_join(values, ', ')}}}")
    if operation in {"length", "range"}:
        left = f"len({subject})" if operation == "length" else subject
        right = f"== {values[0]}" if len(values) == 1 else f"∈ [{_join(values, ', ')}]"
        return _bounded(f"{left} {right}{unit}")
    if operation == "equals":
        return _bounded(f"{subject} == {values[0]}")
    return _bounded(f"{operation}({subject}, {values[0]}){unit}")


def _boolean(expression: ConstraintBoolean, parts: list[str]) -> str:
    if expression.operation in {"true", "false"}:
        return expression.operation
    if expression.operation == "not":
        return _bounded(f"¬({parts[0]})")
    separator = " ∧ " if expression.operation == "and" else " ∨ "
    return _bounded(f"({_join(parts, separator)})")


def render_constraint(expression: ConstraintExpr) -> str:
    """Render units and subjects explicitly, bounding depth, work and output size.

    A display beyond 128 levels, 16,384 visited expressions or 131,072 characters
    returns an explicit limit marker. The typed predicate remains authoritative.
    """
    pending = [(expression, 0, False)]
    results: list[str] = []
    visits = 0
    try:
        while pending:
            current, depth, visited = pending.pop()
            if depth > 128:
                raise _RenderLimitError
            if visited:
                current = cast(ConstraintBoolean, current)
                start = len(results) - len(current.terms)
                parts = results[start:]
                del results[start:]
                results.append(_boolean(current, parts))
            else:
                visits += 1
                if visits > 16_384:
                    raise _RenderLimitError
                if isinstance(current, ConstraintBoolean):
                    pending.append((current, depth, True))
                    pending.extend((term, depth + 1, False) for term in reversed(current.terms))
                elif isinstance(current, ParameterForward):
                    results.append(f"{_subject(current.argument)} ← caller.p[{current.parameter}]")
                else:
                    results.append(_predicate(current))
        return results[0]
    except _RenderLimitError:
        return "… (rendering limit exceeded)"
