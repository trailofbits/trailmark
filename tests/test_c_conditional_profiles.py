"""Profile bounds, branch priority and byte mapping are shared frontend contracts."""

from dataclasses import FrozenInstanceError

import pytest

from trailmark.parsers._c_conditional_profiles import (
    CONDITIONAL,
    SourceProfile,
    condition,
    profile_views,
)

pytestmark = pytest.mark.mutation_fast


def _views(source: bytes) -> list[SourceProfile]:
    directives = []
    offset = 0
    for line in source.splitlines(keepends=True):
        match = CONDITIONAL.match(line)
        if match is not None:
            kind = match[1]
            predicate = condition(line, kind) if kind not in {b"else", b"endif"} else ("", True)
            directives.append((offset, offset + len(line.rstrip(b"\r\n")), kind, predicate))
        offset += len(line)
    return list(profile_views(source, directives))


@pytest.mark.parametrize(("atoms", "expected", "complete"), [(6, 64, True), (7, 16, False)])
def test_enumeration_is_exhaustive_through_six_atoms_then_reports_its_limit(
    atoms: int, expected: int, complete: bool
) -> None:
    source = b"".join(f"#if F{i}\nyes{i}\n#else\nno{i}\n#endif\n".encode() for i in range(atoms))
    views = _views(source)
    assert len(views) == expected
    assert all(view.complete is complete for view in views)
    assert all(len(view.source) == len(source) for view in views)
    assert all(view.source.count(b"\n") == source.count(b"\n") for view in views)
    combinations = {
        tuple(f"yes{i}".encode() in view.source for i in range(atoms)) for view in views
    }
    assert len(combinations) == expected
    assert (False,) * atoms in combinations and (True,) * atoms in combinations
    if complete:
        assert {sum(values) for values in combinations} == set(range(atoms + 1))
    with pytest.raises(FrozenInstanceError):
        views[0].complete = not complete  # ty: ignore[invalid-assignment]


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"])
def test_elif_selects_only_the_first_matching_arm(newline: bytes) -> None:
    source = newline.join(
        (b"#if A", b"first", b"#elif B", b"second", b"#else", b"third", b"#endif", b"")
    )
    views = _views(source)
    assert {
        view.evidence: tuple(
            word for word in (b"first", b"second", b"third") if word in view.source
        )
        for view in views
    } == {
        "A=false; B=false": (b"third",),
        "A=false; B=true": (b"second",),
        "A=true; B=false": (b"first",),
    }
    assert all(
        bytes(byte for byte in view.source if byte in (10, 13))
        == bytes(byte for byte in source if byte in (10, 13))
        for view in views
    )


@pytest.mark.parametrize(("literal", "expected"), [(b"0", b"off"), (b"1", b"on")])
def test_literal_conditions_do_not_become_profile_variables(
    literal: bytes, expected: bytes
) -> None:
    (view,) = _views(b"#if " + literal + b"\non\n#else\noff\n#endif\n")
    assert view.source.split() == [expected]
    assert view.evidence == "" and view.complete is True


@pytest.mark.parametrize(
    "source", [b"plain\n", b"#else\nbad\n", b"#if A\nnever closed\n", b"#endif\n"]
)
def test_absent_or_unmatched_directives_produce_no_profile(source: bytes) -> None:
    assert _views(source) == []


def test_defined_and_not_defined_stay_correlated_across_groups() -> None:
    views = _views(b"#ifdef X\nyes\n#endif\n#if !defined(X)\nno\n#endif\n")
    assert {view.evidence: view.source.split() for view in views} == {
        "defined(X)=false": [b"no"],
        "defined(X)=true": [b"yes"],
    }
