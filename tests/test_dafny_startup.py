"""Dafny selects one legal startup method in each included program."""

from pathlib import Path

import pytest

from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _selected(root: Path) -> list[str]:
    engine = QueryEngine.from_directory(str(root), language="auto")
    assert not engine.parse_diagnostics()
    tags = sorted(e["node_id"] for e in engine.attack_surface())
    reported = sorted(e["node_id"] for e in engine.entrypoint_evidence() if e["reported"])
    assert tags == reported
    return tags


@pytest.mark.parametrize("attribute", ["{:main}", "{:main true}", "{:main false}"])
def test_explicit_attribute_outranks_main_in_either_order(tmp_path: Path, attribute: str) -> None:
    file = tmp_path / "app.dfy"
    default = "method Main() {}"
    start = f"module Commands {{ method {attribute} Start() requires true {{}} }}"
    for declarations in ((default, start), (start, default)):
        file.write_text("\n".join(declarations))
        assert _selected(tmp_path) == ["app:Commands.Start"]
    file.write_text(default + "\nmethod Start() {}")
    assert _selected(tmp_path) == ["app:Main"]


@pytest.mark.parametrize(
    "source",
    [
        "method Main() {} module B { method Main() {} }",
        "method {:main} Start() {} method {:main false} Main() {}",
        "method {:main} Start(n: int) {} method Main() {}",
        "ghost method {:main} Start() {} method Main() {}",
        "method Main<T>() {}",
        "method Main(n: int) {}",
        "method Main(ns: seq<int>) {}",
        "method Main(args: seq<string>, more: seq<string>) {}",
        "method Main() returns (n: int) { n := 1; }",
        "method Main() requires true {}",
        "method Main() modifies {} {}",
        "class C { constructor() {} method Main() {} }",
    ],
)
def test_invalid_or_ambiguous_startup_has_no_fallback(tmp_path: Path, source: str) -> None:
    (tmp_path / "app.dfy").write_text(source)
    assert _selected(tmp_path) == []


@pytest.mark.parametrize(
    ("source", "name"),
    [
        ("abstract module M { method {:main} Start() {} } method Main() {}", "Main"),
        ("class C { constructor() {} static method Main() {} }", "C.Main"),
        ("class C { method Main() {} }", "C.Main"),
        ("method Main(ghost n: int, args: seq<string>) {}", "Main"),
        ("method Main(args: seq<seq<char>>) {}", "Main"),
        ("method Main() returns (ghost n: int) {}", "Main"),
        ("method Main() ensures true {}", "Main"),
    ],
)
def test_legal_startup_forms(tmp_path: Path, source: str, name: str) -> None:
    (tmp_path / "app.dfy").write_text(source)
    assert _selected(tmp_path) == [f"app:{name}"]


def test_precedence_follows_includes_and_preserves_other_programs(tmp_path: Path) -> None:
    app, base = tmp_path / "app.dfy", tmp_path / "base.dfy"
    default = "method Main() {}"
    explicit = "method {:main} Start() {}"
    (tmp_path / "other.dfy").write_text(default)
    (tmp_path / "shared.dfy").write_text('include "base.dfy"\n')
    for root, included, expected in (
        (default, explicit, "base:Start"),
        (explicit, default, "app:Start"),
    ):
        app.write_text('include "shared.dfy"\n' + root)
        base.write_text(included)
        assert _selected(tmp_path) == [expected, "other:Main"]
    app.write_text(explicit)
    assert _selected(tmp_path) == ["app:Start", "base:Main", "other:Main"]
