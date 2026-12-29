"""Smoke-test an installed distribution against every registered parser."""

from __future__ import annotations

import re
import sys
from importlib.metadata import files, metadata
from pathlib import Path
from tempfile import TemporaryDirectory

import tree_sitter_rust
import tree_sitter_sql
from tree_sitter import Language

from trailmark.models.edges import EdgeKind
from trailmark.parse import parse_directory, parse_file, supported_languages
from trailmark.parsers.rust.parser import RustParser


def _check_installed_verus_parser() -> None:
    """Exercise the vendored grammar from the installed distribution."""
    source = """\
/* Ī/ į* ordinary Unicode comment contents */
fn host() {}
verus! {
    /* Ī/ į* ordinary Unicode comment contents */
    proof fn verified() {
        host();
    }
}
"""
    with TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "verified.rs"
        path.write_text(source)
        graph = RustParser().parse_file(str(path))

    names = set(graph.nodes)
    if names != {"verified", "verified:host", "verified:verified"}:
        msg = "installed Rust parser did not extract functions from a verus! block"
        raise RuntimeError(msg)
    calls = [(e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.CALLS]
    if calls != [("verified:verified", "verified:host")] or len(graph.edges) != 3:
        raise RuntimeError("installed Verus parser did not produce the expected call graph")


def _check_parser_fixtures(fixture_root: Path) -> None:
    missing: list[str] = []
    for language in supported_languages():
        fixture = fixture_root / language
        if not fixture.is_dir():
            missing.append(language)
            continue
        graph = parse_directory(str(fixture), language)
        if not graph.nodes:
            msg = f"installed parser produced no nodes for {language}"
            raise RuntimeError(msg)
    if missing:
        msg = f"missing installed-package fixtures: {', '.join(missing)}"
        raise RuntimeError(msg)


def _check_distribution_metadata() -> None:
    for name, binding in (("rust", tree_sitter_rust), ("sql", tree_sitter_sql)):
        if Language(binding.language()).name != name:
            msg = f"tree-sitter-{name} did not load the expected grammar"
            raise RuntimeError(msg)
        grammar_files = files(f"tree-sitter-{name}") or ()
        if not any("license" in str(path).lower() for path in grammar_files):
            msg = f"tree-sitter-{name} distribution does not include its license metadata"
            raise RuntimeError(msg)
    trailmark_files = files("trailmark") or ()
    required_binary_modules = {
        "trailmark/models/binary.py",
        "trailmark/storage/binary_index.py",
        "trailmark/analysis/native_binary/__init__.py",
        "trailmark/analysis/native_binary/linkage.py",
    }
    if not required_binary_modules <= {str(path) for path in trailmark_files}:
        raise RuntimeError("distribution is missing binary evidence modules")
    requirements = metadata("trailmark").get_all("Requires-Dist") or []
    if not any(value.startswith("lief") and "binary" in value for value in requirements):
        raise RuntimeError("distribution is missing the optional binary dependency")
    notices = [p for p in trailmark_files if p.name == "NOTICE" and "licenses" in p.parts]
    if len(notices) != 1:
        raise RuntimeError("distribution is missing its third-party notices")
    grammars = set(
        re.findall(r"tree_sitter_custom/([a-z_]+)/", Path(notices[0].locate()).read_text())
    )
    if not grammars:
        raise RuntimeError("distribution notices contain no bundled grammar inventory")
    for grammar in grammars:
        if not any(
            str(p).endswith(f"tree_sitter_custom/{grammar}/LICENSE") for p in trailmark_files
        ):
            raise RuntimeError(f"distribution is missing the {grammar} grammar license")
    if not any(str(p).endswith("tree_sitter_custom/move/NOTICE") for p in trailmark_files):
        raise RuntimeError("trailmark distribution does not include the bundled Move notices")
    binaries = [str(p) for p in trailmark_files if str(p).endswith((".so", ".pyd", ".dylib"))]
    if binaries:
        raise RuntimeError(
            f"distribution unexpectedly includes native grammar binaries: {binaries}"
        )


def _check_binary_facade_without_optional_dependency() -> None:
    from trailmark.models import BinaryImportOptions, CodeGraph
    from trailmark.query.api import QueryEngine

    assert BinaryImportOptions().backend == "auto"
    engine = QueryEngine.from_graph(CodeGraph())
    assert engine.binary_artifacts() == []
    assert engine.binary_ranges("missing") == []
    assert engine.source_at_address("missing", 0) == []


def _check_installed_move_parser() -> None:
    with TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "bank.move"
        path.write_text(
            "module 0x1::bank { struct Account has key { value: u64 } "
            "fun helper() {} package fun check() acquires Account { helper(); } }"
        )
        graph = parse_file(str(path), "move", strict=True)
    calls = {(e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.CALLS}
    if calls != {("bank:0x1::bank:check", "bank:0x1::bank:helper")}:
        raise RuntimeError("installed Move grammar did not produce the expected call graph")


def main() -> None:
    _check_parser_fixtures(Path(sys.argv[1]).resolve())
    _check_distribution_metadata()
    _check_binary_facade_without_optional_dependency()
    _check_installed_verus_parser()
    _check_installed_move_parser()


if __name__ == "__main__":
    main()
