"""Fold compatible predicate facts into immutable, deliberately incomplete domains."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal, cast

from trailmark.models.constraints import (
    ArgumentRef,
    ConstraintLiteral,
    ConstraintPredicate,
    ConstraintSlice,
    ConstraintSort,
    ConstraintUnit,
    ParameterRef,
)

type Subject = ArgumentRef | ParameterRef
type Number = int | float
type SequenceValue = str | bytes
type Decision = Literal["yes", "no", "unknown"]


@dataclass(frozen=True)
class Atom:
    predicate: ConstraintPredicate
    negated: bool = False


@dataclass(frozen=True, kw_only=True)
class Domain:
    subject: Subject
    sort: str | None = None
    unit: ConstraintUnit | None = None
    values: frozenset[ConstraintLiteral] | None = None
    minimum: Number | None = None
    maximum: Number | None = None
    min_length: int = 0
    max_length: int | None = None
    prefix: SequenceValue | None = None
    suffix: SequenceValue | None = None
    charset: frozenset[str | int] | None = None
    required: frozenset[SequenceValue] = frozenset()
    excluded: frozenset[SequenceValue] = frozenset()
    types: frozenset[str] = frozenset()
    unknown: bool = False
    impossible: bool = False


def sequence(literal: ConstraintLiteral) -> SequenceValue | None:
    if literal.sort == "bytes":
        return bytes.fromhex(cast(str, literal.value))
    return cast(str, literal.value) if literal.sort == "text" else None


def _operand(predicate: ConstraintPredicate) -> SequenceValue:
    value = sequence(predicate.values[0])
    if value is None:
        raise ValueError("Sequence predicate requires a sequence literal")
    return value


def starts(value: SequenceValue, pattern: SequenceValue) -> bool:
    if isinstance(value, bytes):
        return isinstance(pattern, bytes) and value.startswith(pattern)
    return isinstance(pattern, str) and value.startswith(pattern)


def ends(value: SequenceValue, pattern: SequenceValue) -> bool:
    if isinstance(value, bytes):
        return isinstance(pattern, bytes) and value.endswith(pattern)
    return isinstance(pattern, str) and value.endswith(pattern)


def contains(value: SequenceValue, pattern: SequenceValue) -> bool:
    if isinstance(value, bytes):
        return isinstance(pattern, bytes) and pattern in value
    return isinstance(pattern, str) and pattern in value


def characters(value: SequenceValue) -> frozenset[str | int]:
    return frozenset(value)


def _size(value: SequenceValue, unit: ConstraintUnit | None) -> int:
    if unit == "utf16_code_units" and isinstance(value, str):
        return sum(2 if ord(character) > 0xFFFF else 1 for character in value)
    return len(value)


def predicate_sort(predicate: ConstraintPredicate) -> str | None:
    if predicate.operation == "type":
        return None
    if predicate.operation == "length":
        return {
            "bytes": "bytes",
            "codepoints": "text",
            "utf16_code_units": "text",
            "elements": "sequence",
        }[cast(str, predicate.unit)]
    return predicate.values[0].sort


def disagrees(expected: str | None, observed: str | None) -> bool:
    return expected is not None and observed is not None and expected != observed


def _type_conflict(types: frozenset[str], sort: str | None) -> bool:
    concrete = types - {"sequence"}
    return sort is not None and (
        bool(concrete)
        and concrete != {sort}
        or "sequence" in types
        and sort not in {"sequence", "text", "bytes"}
    )


def compatible(domain: Domain, predicate: ConstraintPredicate) -> Domain:
    observed = predicate_sort(predicate)
    sort = domain.sort or observed
    unit = domain.unit or predicate.unit
    unknown = (
        domain.unknown
        or disagrees(domain.sort, observed)
        or disagrees(domain.unit, predicate.unit)
        or _type_conflict(domain.types, sort)
    )
    return replace(domain, sort=sort, unit=unit, unknown=unknown)


def _maximum(current: Number | None, bound: Number) -> Number:
    return bound if current is None else max(current, bound)


def _minimum(current: Number | None, bound: Number) -> Number:
    return bound if current is None else min(current, bound)


def limits(predicate: ConstraintPredicate) -> tuple[Number, Number]:
    return cast(Number, predicate.values[0].value), cast(Number, predicate.values[-1].value)


def _fold_values(domain: Domain, predicate: ConstraintPredicate) -> Domain:
    values = frozenset(predicate.values)
    return replace(domain, values=values if domain.values is None else domain.values & values)


def _fold_range(domain: Domain, predicate: ConstraintPredicate) -> Domain:
    lower, upper = limits(predicate)
    return replace(
        domain, minimum=_maximum(domain.minimum, lower), maximum=_minimum(domain.maximum, upper)
    )


def _fold_length(domain: Domain, predicate: ConstraintPredicate) -> Domain:
    lower, upper = limits(predicate)
    return replace(
        domain,
        min_length=max(domain.min_length, cast(int, lower)),
        max_length=cast(int, _minimum(domain.max_length, upper)),
    )


def _fold_affix(domain: Domain, predicate: ConstraintPredicate) -> Domain:
    value = _operand(predicate)
    current = domain.prefix if predicate.operation == "prefix" else domain.suffix
    matches = starts if predicate.operation == "prefix" else ends
    if current is not None and not (matches(current, value) or matches(value, current)):
        return replace(domain, impossible=True)
    strongest = max((current if current is not None else value, value), key=len)
    if predicate.operation == "prefix":
        return replace(domain, prefix=strongest, min_length=max(domain.min_length, len(strongest)))
    return replace(domain, suffix=strongest, min_length=max(domain.min_length, len(strongest)))


def _fold_charset(domain: Domain, predicate: ConstraintPredicate) -> Domain:
    allowed = characters(_operand(predicate))
    return replace(domain, charset=allowed if domain.charset is None else domain.charset & allowed)


def _fold_type(domain: Domain, predicate: ConstraintPredicate) -> Domain:
    types = domain.types | {cast(str, predicate.values[0].value)}
    return replace(domain, types=types, unknown=_type_conflict(types, domain.sort))


def _fold_contains(domain: Domain, predicate: ConstraintPredicate) -> Domain:
    value = _operand(predicate)
    return replace(
        domain, required=domain.required | {value}, min_length=max(domain.min_length, len(value))
    )


_FOLDERS = {
    "type": _fold_type,
    "equals": _fold_values,
    "one_of": _fold_values,
    "range": _fold_range,
    "length": _fold_length,
    "prefix": _fold_affix,
    "suffix": _fold_affix,
    "charset": _fold_charset,
    "contains": _fold_contains,
}


def _fold_atom(domain: Domain, atom: Atom) -> Domain:
    domain = compatible(domain, atom.predicate)
    if domain.unknown:
        return domain
    if atom.negated:
        return replace(domain, excluded=domain.excluded | {_operand(atom.predicate)})
    return _FOLDERS[atom.predicate.operation](domain, atom.predicate)


def _required_sequences(domain: Domain) -> tuple[SequenceValue, ...]:
    return tuple(value for value in (domain.prefix, domain.suffix) if value is not None) + tuple(
        domain.required
    )


def _sequence_conflict(domain: Domain) -> bool:
    required = _required_sequences(domain)
    if domain.charset is not None and any(
        not characters(value) <= domain.charset for value in required
    ):
        return True
    return any(contains(value, excluded) for value in required for excluded in domain.excluded)


def _interval_empty(lower: Number | None, upper: Number | None) -> bool:
    return lower is not None and upper is not None and lower > upper


def contradictory(domain: Domain) -> bool:
    return (
        domain.impossible
        or domain.values == frozenset()
        or _interval_empty(domain.minimum, domain.maximum)
        or _interval_empty(domain.min_length, domain.max_length)
        or _sequence_conflict(domain)
    )


def _numeric_matches(domain: Domain, literal: ConstraintLiteral) -> bool:
    value = cast(Number, literal.value)
    return (domain.minimum is None or value >= domain.minimum) and (
        domain.maximum is None or value <= domain.maximum
    )


def _affixes_match(domain: Domain, value: SequenceValue) -> bool:
    return (domain.prefix is None or starts(value, domain.prefix)) and (
        domain.suffix is None or ends(value, domain.suffix)
    )


def _patterns_match(domain: Domain, value: SequenceValue) -> bool:
    return all(contains(value, part) for part in domain.required) and not any(
        contains(value, part) for part in domain.excluded
    )


def _sequence_matches(domain: Domain, value: SequenceValue) -> bool:
    size = _size(value, domain.unit)
    return (
        size >= domain.min_length
        and (domain.max_length is None or size <= domain.max_length)
        and (domain.charset is None or characters(value) <= domain.charset)
        and _affixes_match(domain, value)
        and _patterns_match(domain, value)
    )


def matches(domain: Domain, literal: ConstraintLiteral) -> bool:
    value = sequence(literal)
    return (
        (domain.values is None or literal in domain.values)
        and not disagrees(domain.sort, literal.sort)
        and _numeric_matches(domain, literal)
        and (value is None or _sequence_matches(domain, value))
    )


def _finish(domain: Domain) -> Domain:
    if domain.charset == frozenset():
        domain = replace(domain, max_length=cast(int, _minimum(domain.max_length, 0)))
    if contradictory(domain):
        return domain
    if (
        domain.values is None
        and domain.sort in {"integer", "real"}
        and domain.minimum == domain.maximum
        and domain.minimum is not None
    ):
        domain = replace(
            domain,
            values=frozenset(
                {ConstraintLiteral(cast(ConstraintSort, domain.sort), domain.minimum)}
            ),
        )
    if domain.values is not None:
        values = frozenset(value for value in domain.values if matches(domain, value))
        return replace(domain, values=values)
    return domain


def _combine_slices(domains: dict[Subject, Domain]) -> None:
    for subject, domain in tuple(domains.items()):
        if subject.slices or domain.prefix is None or domain.unit not in {"bytes", "codepoints"}:
            continue
        tail_subject = replace(
            subject, slices=(ConstraintSlice(len(domain.prefix), None, domain.unit),)
        )
        tail = domains.get(tail_subject)
        if tail is None or tail.charset is None:
            continue
        allowed = characters(domain.prefix) | tail.charset
        domains[subject] = replace(
            domain, charset=allowed if domain.charset is None else domain.charset & allowed
        )


def fold(atoms: tuple[Atom, ...]) -> dict[Subject, Domain] | None:
    domains: dict[Subject, Domain] = {}
    for atom in atoms:
        subject = atom.predicate.subject
        domain = domains.get(subject, Domain(subject=subject))
        domains[subject] = _fold_atom(domain, atom)
    if any(domain.unknown for domain in domains.values()):
        return None
    _combine_slices(domains)
    return {subject: _finish(domain) for subject, domain in domains.items()}
