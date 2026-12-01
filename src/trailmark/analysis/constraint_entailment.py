"""Bounded implication and contradiction checks over explicitly supplied predicate facts."""

from __future__ import annotations

from itertools import chain, product
from typing import Literal, cast

from trailmark.analysis._constraint_domains import (
    Atom,
    Decision,
    Domain,
    Subject,
    characters,
    compatible,
    contains,
    contradictory,
    ends,
    fold,
    limits,
    matches,
    sequence,
    starts,
)
from trailmark.models.constraints import (
    ConstraintBoolean,
    ConstraintExpr,
    ConstraintLiteral,
    ConstraintPredicate,
)

type _DNF = list[tuple[Atom, ...]]


def _atom(expression: ConstraintExpr) -> Atom | None:
    if isinstance(expression, ConstraintPredicate):
        return Atom(expression)
    if (
        isinstance(expression, ConstraintBoolean)
        and expression.operation == "not"
        and isinstance(expression.terms[0], ConstraintPredicate)
        and expression.terms[0].operation == "contains"
    ):
        return Atom(expression.terms[0], negated=True)
    return None


def _leaf(expression: ConstraintExpr) -> _DNF | None:
    atom = _atom(expression)
    if atom is not None:
        return [(atom,)]
    if isinstance(expression, ConstraintBoolean):
        if expression.operation == "true":
            return [()]
        if expression.operation == "false":
            return []
    return None


def _conjoin(parts: list[_DNF]) -> _DNF | None:
    count = 1
    for part in parts:
        count *= len(part)
        if count > 64:
            return None
    return [tuple(chain.from_iterable(combination)) for combination in product(*parts)]


def _merge(operation: str, parts: list[_DNF | None]) -> _DNF | None:
    if any(part is None for part in parts):
        return None
    known = [part for part in parts if part is not None]
    if operation == "and":
        return _conjoin(known)
    if sum(len(part) for part in known) > 64:
        return None
    return [terms for part in known for terms in part]


def _dnf(expression: ConstraintExpr) -> _DNF | None:
    pending = [(expression, 0, False)]
    results: list[_DNF | None] = []
    while pending:
        current, depth, visited = pending.pop()
        if depth > 128:
            return None
        if not isinstance(current, ConstraintBoolean) or current.operation not in {"and", "or"}:
            results.append(_leaf(current))
            continue
        if not visited:
            pending.append((current, depth, True))
            pending.extend((term, depth + 1, False) for term in reversed(current.terms))
            continue
        count = len(current.terms)
        parts = results[-count:]
        del results[-count:]
        results.append(_merge(current.operation, parts))
    return results[0]


def _sequence_operand(predicate: ConstraintPredicate) -> str | bytes:
    return cast(str | bytes, sequence(predicate.values[0]))


def _equals(domain: Domain, predicate: ConstraintPredicate) -> Decision:
    return "unknown" if matches(domain, predicate.values[0]) else "no"


def _one_of(domain: Domain, predicate: ConstraintPredicate) -> Decision:
    return "unknown" if any(matches(domain, value) for value in predicate.values) else "no"


def _range(domain: Domain, predicate: ConstraintPredicate) -> Decision:
    lower, upper = limits(predicate)
    if (
        domain.minimum is not None
        and domain.maximum is not None
        and domain.minimum >= lower
        and domain.maximum <= upper
    ):
        return "yes"
    if (domain.minimum is not None and domain.minimum > upper) or (
        domain.maximum is not None and domain.maximum < lower
    ):
        return "no"
    return "unknown"


def _length(domain: Domain, predicate: ConstraintPredicate) -> Decision:
    lower, upper = limits(predicate)
    if domain.max_length is not None and domain.min_length >= lower and domain.max_length <= upper:
        return "yes"
    if domain.min_length > upper or domain.max_length is not None and domain.max_length < lower:
        return "no"
    return "unknown"


def _affix(domain: Domain, predicate: ConstraintPredicate) -> Decision:
    value = _sequence_operand(predicate)
    current = domain.prefix if predicate.operation == "prefix" else domain.suffix
    accepts = starts if predicate.operation == "prefix" else ends
    if current is not None:
        if accepts(current, value):
            return "yes"
        if not accepts(value, current):
            return "no"
    if domain.max_length is not None and domain.max_length < len(value):
        return "no"
    if domain.charset is not None and not characters(value) <= domain.charset:
        return "no"
    return "unknown"


def _known_sequences(domain: Domain) -> tuple[str | bytes, ...]:
    return tuple(value for value in (domain.prefix, domain.suffix) if value is not None) + tuple(
        domain.required
    )


def _charset(domain: Domain, predicate: ConstraintPredicate) -> Decision:
    allowed = characters(_sequence_operand(predicate))
    if domain.charset is not None:
        if domain.charset <= allowed:
            return "yes"
        if domain.min_length >= 1 and domain.charset.isdisjoint(allowed):
            return "no"
    if any(not characters(value) <= allowed for value in _known_sequences(domain)):
        return "no"
    return "unknown"


def _contains(domain: Domain, predicate: ConstraintPredicate) -> Decision:
    value = _sequence_operand(predicate)
    if any(contains(required, value) for required in _known_sequences(domain)):
        return "yes"
    if domain.charset is not None and not characters(value) <= domain.charset:
        return "no"
    if domain.max_length is not None and domain.max_length < len(value):
        return "no"
    if any(contains(value, forbidden) for forbidden in domain.excluded):
        return "no"
    return "unknown"


_DECISIONS = {
    "equals": _equals,
    "one_of": _one_of,
    "range": _range,
    "length": _length,
    "prefix": _affix,
    "suffix": _affix,
    "charset": _charset,
    "contains": _contains,
}


def _invert(decision: Decision) -> Decision:
    return {"yes": "no", "no": "yes", "unknown": "unknown"}[decision]


def _finite(domain: Domain, atom: Atom) -> Decision:
    query = cast(dict[Subject, Domain], fold((atom,)))[atom.predicate.subject]
    results = [matches(query, value) for value in cast(frozenset[ConstraintLiteral], domain.values)]
    if all(results):
        return "yes"
    return "no" if not any(results) else "unknown"


def _decide(domains: dict[Subject, Domain], atom: Atom) -> Decision:
    predicate = atom.predicate
    domain = compatible(
        domains.get(predicate.subject, Domain(subject=predicate.subject)), predicate
    )
    if domain.unknown:
        return "unknown"
    if predicate.operation == "type":
        return "yes" if predicate.values[0].value in domain.types else "unknown"
    if domain.values is not None:
        return _finite(domain, atom)
    result = _DECISIONS[predicate.operation](domain, predicate)
    return _invert(result) if atom.negated else result


def _query(domains: dict[Subject, Domain], query: _DNF | None) -> Decision:
    if query is None or len(query) > 1:
        return "unknown"
    if not query:
        return "no"
    results = [_decide(domains, atom) for atom in query[0]]
    return min(results, key={"no": 0, "unknown": 1, "yes": 2}.__getitem__, default="yes")


def entails(antecedent: ConstraintExpr, query: ConstraintExpr) -> Decision:
    """Decide only supported implications; every feasible incoming alternative must agree."""
    alternatives, query_terms = _dnf(antecedent), _dnf(query)
    if alternatives is None:
        return "unknown"
    results: list[Decision] = []
    for alternative in alternatives:
        domains = fold(alternative)
        if domains is None:
            results.append("unknown")
        elif not any(contradictory(domain) for domain in domains.values()):
            results.append(_query(domains, query_terms))
    if not results or len(set(results)) != 1:
        return "unknown"
    return results[0]


def satisfiable(expression: ConstraintExpr) -> Literal["no", "unknown"]:
    """Report known contradictions; absence of a contradiction does not prove feasibility."""
    alternatives = _dnf(expression)
    if alternatives is None:
        return "unknown"
    for alternative in alternatives:
        domains = fold(alternative)
        if domains is None or not any(contradictory(domain) for domain in domains.values()):
            return "unknown"
    return "no"
