"""Bounded reasoning checks explicit facts without inventing source constraints."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from itertools import combinations, permutations, product
from typing import cast

import pytest

from tests.parse_work import count_work
from trailmark.analysis._constraint_domains import Atom, Domain
from trailmark.analysis.constraint_entailment import entails, satisfiable
from trailmark.models.constraints import (
    ConstraintBoolean,
    ConstraintExpr,
    ConstraintLiteral,
    ConstraintOperation,
    ConstraintPredicate,
    ConstraintSlice,
    ConstraintUnit,
    ParameterRef,
)

pytestmark = pytest.mark.mutation_fast
_SUBJECT = ParameterRef(0)
_SEQUENCE_OPERATIONS = {"prefix", "suffix", "charset", "contains"}


def _text(
    operation: ConstraintOperation, *values: str, subject: ParameterRef = _SUBJECT
) -> ConstraintPredicate:
    return ConstraintPredicate(
        subject,
        operation,
        tuple(ConstraintLiteral("text", value) for value in values),
        unit="codepoints" if operation in _SEQUENCE_OPERATIONS else None,
    )


def _bytes(
    operation: ConstraintOperation, *values: bytes, subject: ParameterRef = _SUBJECT
) -> ConstraintPredicate:
    return ConstraintPredicate(
        subject,
        operation,
        tuple(ConstraintLiteral("bytes", value.hex()) for value in values),
        unit="bytes" if operation in _SEQUENCE_OPERATIONS else None,
    )


def _number(operation: ConstraintOperation, *values: int | float) -> ConstraintPredicate:
    return ConstraintPredicate(
        _SUBJECT,
        operation,
        tuple(
            ConstraintLiteral("integer" if type(value) is int else "real", value)
            for value in values
        ),
    )


def _length(*values: int, unit: ConstraintUnit = "codepoints") -> ConstraintPredicate:
    return ConstraintPredicate(
        _SUBJECT,
        "length",
        tuple(ConstraintLiteral("integer", value) for value in values),
        unit=unit,
    )


def _and(*terms: ConstraintExpr) -> ConstraintBoolean:
    return ConstraintBoolean("and", terms)


def _or(*terms: ConstraintExpr) -> ConstraintBoolean:
    return ConstraintBoolean("or", terms)


def _not(term: ConstraintExpr) -> ConstraintBoolean:
    return ConstraintBoolean("not", (term,))


def test_entailment_expansion_has_linear_bounded_work() -> None:
    fact = _text("prefix", "safe:")
    work = []
    for count in (100, 400):
        expression = _and(*(fact for _ in range(count)))
        result, visits = count_work(
            lambda expression=expression: entails(expression, fact), max_work=500_000
        )
        assert result == "yes" and visits > 0
        work.append(visits)
    assert work[1] <= 5 * work[0]


def test_boolean_constants_and_false_conjunctions() -> None:
    true, false = ConstraintBoolean("true"), ConstraintBoolean("false")
    assert entails(true, true) == "yes"
    assert entails(true, false) == "no"
    assert entails(false, true) == "unknown"
    assert entails(_and(_text("equals", "a"), false), true) == "unknown"
    assert satisfiable(_and(_text("equals", "a"), false)) == "no"


def test_compatible_affixes_keep_the_strongest_fact_in_either_order() -> None:
    for operation in ("prefix", "suffix"):
        shorter = "a" if operation == "prefix" else "b"
        facts = (_text(operation, shorter), _text(operation, "ab"))
        for terms in permutations(facts):
            assert entails(_and(*terms), _text(operation, "ab")) == "yes"
    assert entails(_text("charset", "abc"), _text("charset", "abc")) == "yes"


def test_length_and_sequence_types_cannot_describe_numeric_values() -> None:
    number = _number("equals", 1)
    sequence_type = _text("type", "sequence")
    for fact in (_length(1), sequence_type):
        for terms in permutations((fact, number)):
            assert entails(_and(*terms), number) == "unknown"
            assert satisfiable(_and(*terms)) == "unknown"


def test_product_cap_rejects_exactly_65_alternatives() -> None:
    def choices(count: int) -> ConstraintBoolean:
        return _or(*(_text("prefix", "safe:") for _ in range(count)))

    query = _text("prefix", "safe:")
    assert entails(_and(choices(5), choices(12)), query) == "yes"
    assert entails(_and(choices(5), choices(13)), query) == "unknown"


@pytest.mark.parametrize(("value", "length"), [("\uffff", 1), ("\U00010000", 2), ("\ud800", 1)])
def test_utf16_counts_bmp_boundary_and_surrogate_units(value: str, length: int) -> None:
    assert entails(_text("equals", value), _length(length, unit="utf16_code_units")) == "yes"
    assert entails(_text("equals", value), _length(length + 1, unit="utf16_code_units")) == "no"


@pytest.mark.parametrize("operation", ["prefix", "suffix"])
def test_affix_cannot_be_longer_than_the_known_value(operation: ConstraintOperation) -> None:
    assert entails(_length(1), _text(operation, "ab")) == "no"


@pytest.mark.parametrize(
    ("antecedent", "query", "result"),
    [
        (_text("equals", "alpha"), _text("equals", "alpha"), "yes"),
        (_text("equals", "alpha"), _text("equals", "beta"), "no"),
        (_text("prefix", "a"), _text("equals", "alpha"), "unknown"),
        (_text("one_of", "a", "b"), _text("one_of", "b", "a", "c"), "yes"),
        (_text("one_of", "a", "b"), _text("one_of", "x", "y"), "no"),
        (_text("one_of", "a", "b"), _text("equals", "a"), "unknown"),
        (_number("range", 2, 8), _number("range", 2, 8), "yes"),
        (_number("range", 2, 8), _number("range", 9, 10), "no"),
        (_number("range", 2, 8), _number("range", -1, 1), "no"),
        (_number("range", 2, 8), _number("range", 8, 9), "unknown"),
        (_number("range", 2, 8), _number("range", 1, 2), "unknown"),
        (_number("range", 7, 7), _number("equals", 7), "yes"),
        (_number("range", 2.0, 8.0), _number("range", 1.0, 9.0), "yes"),
        (_length(2, 8), _length(2, 8), "yes"),
        (_length(2, 8), _length(9, 10), "no"),
        (_length(2, 8), _length(0, 1), "no"),
        (_length(2, 8), _length(8, 9), "unknown"),
        (_text("prefix", "alpha"), _text("prefix", "al"), "yes"),
        (_text("prefix", "alpha"), _text("prefix", "beta"), "no"),
        (_text("prefix", "al"), _text("prefix", "alpha"), "unknown"),
        (_text("suffix", "alpha"), _text("suffix", "ha"), "yes"),
        (_text("suffix", "alpha"), _text("suffix", "beta"), "no"),
        (_text("suffix", "ha"), _text("suffix", "alpha"), "unknown"),
        (_text("charset", "ab"), _text("charset", "abc"), "yes"),
        (_and(_text("charset", "ab"), _length(1, 5)), _text("charset", "cd"), "no"),
        (_text("charset", "ab"), _text("charset", "cd"), "unknown"),
        (_text("prefix", "cab"), _text("charset", "ab"), "no"),
        (_text("prefix", "safe:abc"), _text("contains", "abc"), "yes"),
        (_text("suffix", "abc:end"), _text("contains", "abc"), "yes"),
        (_text("contains", "abc"), _text("contains", "b"), "yes"),
        (_text("charset", "ab"), _text("contains", "c"), "no"),
        (_length(0, 2), _text("contains", "abc"), "no"),
        (_not(_text("contains", "b")), _text("contains", "abc"), "no"),
        (_text("contains", "a"), _text("contains", "b"), "unknown"),
        (_text("type", "text"), _text("type", "text"), "yes"),
        (_text("type", "integer"), _text("type", "text"), "unknown"),
        (_text("charset", "ab"), _not(_text("contains", "\r\n")), "yes"),
        (_text("prefix", "\r\n"), _not(_text("contains", "\r\n")), "no"),
        (_text("prefix", "a"), _not(_text("contains", "b")), "unknown"),
        (_bytes("prefix", b"abc"), _bytes("prefix", b"ab"), "yes"),
        (_bytes("prefix", b"abc"), _bytes("prefix", b"x"), "no"),
        (_bytes("prefix", b"ab"), _bytes("prefix", b"abc"), "unknown"),
        (_bytes("suffix", b"abc"), _bytes("suffix", b"bc"), "yes"),
        (_bytes("suffix", b"abc"), _bytes("suffix", b"x"), "no"),
        (_bytes("suffix", b"bc"), _bytes("suffix", b"abc"), "unknown"),
        (_bytes("equals", b"\xffa"), _bytes("contains", b"\xff"), "yes"),
        (_bytes("equals", b"\xffa"), _bytes("contains", b"x"), "no"),
        (_bytes("charset", b"ab"), _bytes("contains", b"x"), "no"),
        (_bytes("charset", b"ab"), _bytes("charset", b"abc"), "yes"),
    ],
)
def test_atomic_decision_table(
    antecedent: ConstraintExpr, query: ConstraintExpr, result: str
) -> None:
    assert entails(antecedent, query) == result


def test_finite_domains_filter_other_facts_before_answering() -> None:
    narrowed = _and(_number("one_of", -1, 2, 20), _number("range", 0, 10))
    assert entails(narrowed, _number("equals", 2)) == "yes"
    assert entails(_number("range", 0, 10), _number("one_of", -2, 12)) == "no"
    assert entails(_number("range", 0, 10), _number("equals", 12)) == "no"
    strings = _and(_text("one_of", "abc", "ab", "x"), _text("prefix", "a"), _length(3))
    assert entails(strings, _text("equals", "abc")) == "yes"
    assert entails(_text("one_of", "abc", "xyz"), _text("prefix", "a")) == "unknown"
    assert entails(_text("equals", "abc"), _not(_text("contains", "x"))) == "yes"


@pytest.mark.parametrize("bytes_mode", [False, True])
def test_prefix_and_tail_charset_rule_proves_the_crlf_case(bytes_mode: bool) -> None:
    unit: ConstraintUnit = "bytes" if bytes_mode else "codepoints"
    tail = ParameterRef(0, (ConstraintSlice(3, None, unit),))
    prefix = _bytes("prefix", b"v1:") if bytes_mode else _text("prefix", "v1:")
    charset = (
        _bytes("charset", b"0123456789abcdefABCDEF", subject=tail)
        if bytes_mode
        else _text("charset", "0123456789abcdefABCDEF", subject=tail)
    )
    forbidden = _bytes("contains", b"\r\n") if bytes_mode else _text("contains", "\r\n")
    expression = _and(prefix, charset, _length(35, unit=unit))
    assert entails(expression, _not(forbidden)) == "yes"
    assert entails(expression, _length(35, unit=unit)) == "yes"
    assert satisfiable(expression) == "unknown"
    wrong_offset = ParameterRef(0, (ConstraintSlice(4, None, unit),))
    wrong_charset = (
        _bytes("charset", b"0123456789abcdef", subject=wrong_offset)
        if bytes_mode
        else _text("charset", "0123456789abcdef", subject=wrong_offset)
    )
    assert entails(_and(prefix, wrong_charset), _not(forbidden)) == "unknown"


@pytest.mark.parametrize(
    "expression",
    [
        _and(_length(35), _length(36)),
        _and(_number("range", 0, 2), _number("range", 3, 4)),
        _and(_text("equals", "a"), _text("equals", "b")),
        _and(_text("prefix", "a"), _text("prefix", "b")),
        _and(_text("suffix", "a"), _text("suffix", "b")),
        _and(_text("prefix", "abc"), _length(2)),
        _and(_text("charset", ""), _length(1)),
        _and(_text("charset", "a"), _text("contains", "b")),
        _and(_text("prefix", "abc"), _not(_text("contains", "b"))),
        _and(_text("contains", "abc"), _not(_text("contains", "b"))),
        ConstraintBoolean("false"),
    ],
)
def test_known_contradictions_are_not_used_as_vacuous_proofs(expression: ConstraintExpr) -> None:
    assert satisfiable(expression) == "no"
    assert entails(expression, _text("equals", "anything")) == "unknown"


def test_every_feasible_incoming_alternative_must_agree() -> None:
    fact = _or(_text("prefix", "ab"), _text("prefix", "ac"))
    assert entails(fact, _text("prefix", "a")) == "yes"
    assert entails(fact, _text("prefix", "b")) == "no"
    assert entails(fact, _text("prefix", "ab")) == "unknown"
    impossible = _and(_length(1), _length(2))
    assert entails(_or(impossible, _text("prefix", "ab")), _text("prefix", "a")) == "yes"
    assert satisfiable(_or(impossible, impossible)) == "no"
    assert satisfiable(_or(impossible, _text("prefix", "a"))) == "unknown"


def test_unknown_negations_sorts_and_units_stay_unknown() -> None:
    unsupported = _not(_text("equals", "a"))
    assert entails(unsupported, _text("equals", "b")) == "unknown"
    assert satisfiable(unsupported) == "unknown"
    assert entails(_text("equals", "a"), unsupported) == "unknown"
    assert (
        entails(_text("equals", "a"), _or(_text("equals", "a"), _text("equals", "b"))) == "unknown"
    )
    for terms in permutations((_text("prefix", "a"), _number("equals", 1))):
        assert entails(_and(*terms), _number("equals", 1)) == "unknown"
        assert satisfiable(_and(*terms)) == "unknown"
    for terms in permutations((_text("prefix", "a"), _text("type", "integer"))):
        assert entails(_and(*terms), _text("prefix", "a")) == "unknown"
    assert entails(_number("equals", 1), _number("equals", 1.0)) == "unknown"
    mixed_units = _and(_text("prefix", "a"), _length(3, unit="utf16_code_units"))
    assert entails(mixed_units, _text("prefix", "a")) == "unknown"


def test_utf16_lengths_of_finite_values_are_measured_in_the_declared_unit() -> None:
    assert entails(_text("equals", "😀"), _length(2, unit="utf16_code_units")) == "yes"
    assert entails(_text("equals", "😀"), _length(1, unit="utf16_code_units")) == "no"
    assert entails(_text("equals", "😀"), _length(1, unit="codepoints")) == "yes"


def test_bounded_dnf_expansion_handles_the_exact_64_alternative_boundary() -> None:
    fact = _text("prefix", "a")
    assert entails(_or(*(fact for _ in range(64))), fact) == "yes"
    assert entails(_or(*(fact for _ in range(65))), fact) == "unknown"
    pairs = [_or(fact, fact) for _ in range(7)]
    assert entails(_and(*pairs[:6]), fact) == "yes"
    assert entails(_and(*pairs), fact) == "unknown"
    assert satisfiable(_and(*pairs)) == "unknown"


def test_deep_expressions_use_an_explicit_depth_bound() -> None:
    fact = _text("prefix", "a")
    expression: ConstraintExpr = fact
    for _ in range(128):
        expression = _and(expression)
    assert entails(expression, fact) == "yes"
    assert entails(_and(expression), fact) == "unknown"
    assert satisfiable(_and(expression)) == "unknown"
    assert entails(fact, _and(expression)) == "unknown"


def test_domain_values_are_immutable_and_fields_are_named() -> None:
    domain = Domain(subject=_SUBJECT)
    atom = Atom(_text("prefix", "a"))
    with pytest.raises(FrozenInstanceError):
        domain.sort = "text"  # ty: ignore[invalid-assignment]
    with pytest.raises(FrozenInstanceError):
        atom.negated = True  # ty: ignore[invalid-assignment]
    with pytest.raises(TypeError):
        Domain(_SUBJECT)  # ty: ignore[too-many-positional-arguments, missing-argument]


@pytest.mark.parametrize("bytes_mode", [False, True])
def test_contains_rejects_empty_literals(bytes_mode: bool) -> None:
    with pytest.raises(ValueError, match="nonempty literal"):
        if bytes_mode:
            _bytes("contains", b"")
        else:
            _text("contains", "")


def _concrete_value_guard(predicate: ConstraintPredicate, value: str | int) -> bool:
    operands = [item.value for item in predicate.values]
    if predicate.operation in {"equals", "one_of"}:
        return value in operands
    if predicate.operation == "length":
        size = len(cast(str, value))
        return cast(int, operands[0]) <= size <= cast(int, operands[-1])
    if predicate.operation == "range":
        return cast(int, operands[0]) <= cast(int, value) <= cast(int, operands[-1])
    raise AssertionError("Unexpected concrete value operation")


def _concrete_text_guard(predicate: ConstraintPredicate, value: str) -> bool:
    pattern = cast(str, predicate.values[0].value)
    if predicate.operation == "prefix":
        return value.startswith(pattern)
    if predicate.operation == "suffix":
        return value.endswith(pattern)
    if predicate.operation == "charset":
        return set(value) <= set(pattern)
    if predicate.operation == "contains":
        return pattern in value
    raise AssertionError("Unexpected concrete text operation")


def _concrete(expression: ConstraintExpr, value: str | int) -> bool:
    if isinstance(expression, ConstraintBoolean):
        if expression.operation in {"true", "false"}:
            return expression.operation == "true"
        if expression.operation == "not":
            return not _concrete(expression.terms[0], value)
        terms = (_concrete(term, value) for term in expression.terms)
        return all(terms) if expression.operation == "and" else any(terms)
    assert isinstance(expression, ConstraintPredicate)
    if expression.operation in {"equals", "one_of", "length", "range"}:
        return _concrete_value_guard(expression, value)
    return _concrete_text_guard(expression, cast(str, value))


@pytest.mark.parametrize(("left", "right"), list(product((False, True), repeat=2)))
def test_concrete_interpreter_matches_boolean_truth_tables(left: bool, right: bool) -> None:
    first = _text("equals", "a" if left else "b")
    second = _text("equals", "a" if right else "b")
    assert _concrete(ConstraintBoolean("true"), "a") is True
    assert _concrete(ConstraintBoolean("false"), "a") is False
    assert _concrete(_and(first, second), "a") is (left and right)
    assert _concrete(_or(first, second), "a") is (left or right)
    assert _concrete(_not(first), "a") is (not left)


def _assert_sound_answers(
    expression: ConstraintExpr, queries: list[ConstraintExpr], universe: list[str | int]
) -> None:
    admitted = [value for value in universe if _concrete(expression, value)]
    if satisfiable(expression) == "no":
        assert not admitted
    for query in queries:
        answer = entails(expression, query)
        if answer == "yes":
            assert all(_concrete(query, value) for value in admitted), (expression, query, admitted)
        elif answer == "no":
            assert all(not _concrete(query, value) for value in admitted), (
                expression,
                query,
                admitted,
            )


def test_string_proofs_agree_with_a_bounded_concrete_interpreter() -> None:
    universe: list[str | int] = [
        "".join(chars) for size in range(5) for chars in product("ab\r\n", repeat=size)
    ]
    facts: list[ConstraintExpr] = [
        _text("prefix", "a"),
        _text("prefix", "ab"),
        _text("suffix", "b"),
        _text("charset", "ab"),
        _text("charset", "a"),
        _text("contains", "b"),
        _not(_text("contains", "ab")),
        _length(0, 2),
        _length(2, 3),
        _text("one_of", "", "a", "bb"),
    ]
    for left, right in combinations(facts, 2):
        _assert_sound_answers(_and(left, right), facts, universe)
        _assert_sound_answers(_and(right, left), facts, universe)


def test_numeric_proofs_agree_with_a_complete_small_integer_domain() -> None:
    facts: list[ConstraintExpr] = [
        _number("equals", 0),
        _number("one_of", -1, 1),
        _number("range", -2, 0),
        _number("range", 0, 2),
    ]
    universe: list[str | int] = list(range(-2, 3))
    for left, right in combinations(facts, 2):
        expression = _and(_number("range", -2, 2), left, right)
        _assert_sound_answers(expression, facts, universe)


def test_nested_boolean_proofs_agree_with_a_bounded_concrete_interpreter() -> None:
    universe: list[str | int] = [
        "".join(chars) for size in range(4) for chars in product("ab", repeat=size)
    ]
    exact, prefix, suffix = _text("equals", "ab"), _text("prefix", "a"), _text("suffix", "b")
    facts: list[ConstraintExpr] = [
        ConstraintBoolean("true"),
        ConstraintBoolean("false"),
        exact,
        prefix,
        suffix,
        _length(0, 2),
    ]
    queries = [*facts, _or(exact, prefix), _not(_and(prefix, suffix))]
    for left, right in combinations(facts, 2):
        for expression in (
            _or(left, right),
            _not(_or(left, right)),
            _and(left, _or(right, _not(left))),
            _or(_and(left, right), _not(right)),
        ):
            _assert_sound_answers(expression, queries, universe)
