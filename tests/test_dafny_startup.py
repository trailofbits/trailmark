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


def test_uninspected_includes_preserve_the_visible_startup_site(tmp_path: Path) -> None:
    app = tmp_path / "app.dfy"
    app.write_text(
        'include "library.dfy"\ninclude "core/helpers.dfy"\n'
        "module Tool {\n  method Main(argv: seq<string>) {}\n}\n"
    )
    engine = QueryEngine.from_directory(str(tmp_path), language="auto", strict=True)
    assert not engine.parse_diagnostics()
    tags = [(t["node_id"], t["kind"]) for t in engine.attack_surface()]
    assert tags == [("app:Tool.Main", "user_input")]
    [site] = engine.entrypoint_evidence()
    assert site["reported"] and site["node_id"] == "app:Tool.Main"
    assert site["rule"] == "main_name"
    assert site["unresolved"] == ["runtime_activation"]
    assert site["location"]["file_path"] == str(app)
    assert site["location"]["start_line"] == 4
    restored = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    assert restored.entrypoint_evidence() == [site]


def test_shared_unresolved_include_does_not_join_separate_roots(tmp_path: Path) -> None:
    for name in ("A", "B"):
        (tmp_path / f"{name}.dfy").write_text(
            f'include "shared.dfy"\nmodule {name} {{ method Main() {{}} }}'
        )
    assert _selected(tmp_path) == ["A:A.Main", "B:B.Main"]
    (tmp_path / "shared.dfy").write_text("method {:main} Start() {}")
    assert _selected(tmp_path) == ["shared:Start"]


def test_named_import_does_not_include_a_same_named_file(tmp_path: Path) -> None:
    # Types.dfy defines module Library outside the selected files. The
    # separately inspected Library.dfy happens to have that module's name.
    app = tmp_path / "App.dfy"
    (tmp_path / "Library.dfy").write_text("method {:main} Launch() {}")
    body = "import Target = Library\nmethod Main() {}"
    app.write_text('include "Types.dfy"\n' + body)
    assert _selected(tmp_path) == ["App:Main", "Library:Launch"]
    for count in (1, 2):
        app.write_text('include "Types.dfy"\n' + 'include "Library.dfy"\n' * count + body)
        assert _selected(tmp_path) == ["Library:Launch"]


def test_missing_include_preserves_precedence_in_resolved_files(tmp_path: Path) -> None:
    app, base = tmp_path / "app.dfy", tmp_path / "base.dfy"
    app.write_text('include "base.dfy"\ninclude "optional.dfy"\nmethod Main() {}')
    base.write_text("method {:main} Start() {}")
    assert _selected(tmp_path) == ["base:Start"]
    base.write_text("method {:main} Start(n: int) {}")
    assert _selected(tmp_path) == []
    base.write_text("module Other { method Main() {} }")
    assert _selected(tmp_path) == []


def test_include_cycle_selects_once_and_respects_incoming_roots(tmp_path: Path) -> None:
    (tmp_path / "other.dfy").write_text("method Main() {}")
    (tmp_path / "a.dfy").write_text('include "b.dfy"\nmethod Main() {}')
    b = tmp_path / "b.dfy"
    b.write_text('include "a.dfy"\n')
    assert _selected(tmp_path) == ["a:Main", "other:Main"]
    b.write_text('include "a.dfy"\nmethod {:main} Start() {}')
    assert _selected(tmp_path) == ["b:Start", "other:Main"]
    b.write_text('include "a.dfy"\nmodule Extra { method Main() {} }')
    assert _selected(tmp_path) == ["other:Main"]
    b.write_text('include "a.dfy"\n')
    (tmp_path / "app.dfy").write_text('include "b.dfy"\nmethod {:main} Launch() {}')
    assert _selected(tmp_path) == ["app:Launch", "other:Main"]
