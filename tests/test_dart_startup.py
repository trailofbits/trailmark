"""Dart launch signatures and independent native callback evidence."""

from pathlib import Path

import pytest

from tests.parse_work import count_work
from trailmark.analysis.entrypoints import detect_entrypoints
from trailmark.parse import parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


@pytest.mark.parametrize("invalid", ["int args", "List<int> args", "[int? args]"])
def test_incompatible_argument_removes_only_the_cli_entry(tmp_path: Path, invalid: str) -> None:
    (tmp_path / "steady.dart").write_text("void main() {}\n")

    def snapshot(arguments: str) -> QueryEngine:
        (tmp_path / "app.dart").write_text(
            f"void ping() {{}}\nvoid main({arguments}) {{ ping(); }}\n"
        )
        engine = QueryEngine.from_directory(str(tmp_path), "dart", strict=True)
        return QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)

    before = snapshot("List<String> args")
    after = snapshot(invalid)
    assert {e["node_id"] for e in before.attack_surface()} == {"app:main", "steady:main"}
    (evidence,) = before.entrypoint_evidence("app:main")
    assert evidence["rule"] == "main_name" and evidence["basis"] == "heuristic"
    assert (evidence["location"]["start_line"], evidence["location"]["start_col"]) == (2, 0)
    assert before.entrypoint_paths_to("ping") == [["app:main", "app:ping"]]
    assert [e["node_id"] for e in after.attack_surface()] == ["steady:main"]
    assert after.entrypoint_evidence("app:main") == []
    assert after.entrypoint_paths_to("ping") == []
    assert [r["id"] for r in after.callers_of("ping")] == ["app:main"]


@pytest.mark.parametrize(
    "arguments",
    [
        "",
        "args",
        "dynamic args",
        "Object? args",
        "List args",
        "Iterable<String?>? args",
        "List</* type */ Object> args",
        "List<Pattern> args",
        "List<Comparable<String>> args",
        "[List<String>? args]",
        "{int required = 1}",
        "List<String> args, dynamic message",
        "List<String> args, [Object? message, int flag = 1]",
        "List<String> args, {int flag = 1}",
    ],
)
def test_dart_argument_supertypes_and_optional_forms(tmp_path: Path, arguments: str) -> None:
    (tmp_path / "app.dart").write_text(f"Future<void> main({arguments}) async {{}}\n")
    engine = QueryEngine.from_directory(str(tmp_path), "dart", strict=True)
    (entry,) = engine.attack_surface()
    assert (entry["node_id"], entry["kind"], entry["trust_level"], entry["asset_value"]) == (
        "app:main",
        "user_input",
        "trusted_internal",
        "low",
    )


@pytest.mark.parametrize(
    "arguments",
    [
        "List<String> args, Object? message, int third",
        "{required List<String> args}",
        "List<String> args, {required int flag}",
        "List<Comparable<int>> args",
        "Iterable<List<String>> args",
        "void Function() args",
        "(int, int) args",
        "String args",
        "final List<String> args",
        "var args",
    ],
)
def test_dart_ineligible_signatures_are_still_declarations(tmp_path: Path, arguments: str) -> None:
    path = tmp_path / "app.dart"
    path.write_text(f"void main({arguments}) {{}}\n")
    graph = parse_file(str(path), "dart", strict=True)
    assert "app:main" in graph.nodes
    assert not detect_entrypoints(graph, str(tmp_path))
    assert not graph.entrypoint_evidence


@pytest.mark.parametrize(
    ("context", "parameter", "launches"),
    [
        ("typedef Args = List<String>;", "Args", True),
        ("typedef Args = int;", "Args", False),
        ("typedef A = B;\ntypedef B = List<String>;", "A", True),
        ("typedef A = B;\ntypedef B = A;", "A", False),
        ("typedef Args<T> = List<T>;", "Args<String>", True),
        ("typedef Args<T> = List<T>;", "Args<int>", False),
        ("typedef Words = String;", "List<Words>", True),
        ("class String {}", "List<String>", False),
        ("import 'dart:core' as core;", "core.List<core.String>", True),
        ("import 'dart:core' as core;", "core.int", False),
        ("import 'dart:async';", "FutureOr<List<String>>", True),
        ("import 'dart:async' as a;", "a.FutureOr<List<String>>", True),
    ],
)
def test_dart_argument_type_names(
    tmp_path: Path, context: str, parameter: str, launches: bool
) -> None:
    path = tmp_path / "app.dart"
    path.write_text(f"{context}\nvoid main({parameter} args) {{}}\n")
    graph = parse_file(str(path), "dart", strict=True)
    assert "app:main" in graph.nodes
    # Alias expansion must follow a chain but stop when it revisits a name.
    entries, _ = count_work(lambda: detect_entrypoints(graph, str(tmp_path)), max_work=10_000)
    assert list(entries) == (["app:main"] if launches else [])


def test_type_parameter_shadows_core_string(tmp_path: Path) -> None:
    path = tmp_path / "app.dart"
    path.write_text("void main<String>(List<String> args) {}\n")
    graph = parse_file(str(path), "dart", strict=True)
    assert "app:main" in graph.nodes
    assert not detect_entrypoints(graph, str(tmp_path))


def test_incompatible_main_does_not_hide_a_native_marker(tmp_path: Path) -> None:
    (tmp_path / "app.dart").write_text("@pragma('vm:entry-point')\nvoid main(int value) {}\n")
    engine = QueryEngine.from_directory(str(tmp_path), "dart", strict=True)
    (entry,) = engine.attack_surface()
    assert (entry["node_id"], entry["kind"]) == ("app:main", "api")
    (marker,) = engine.entrypoint_evidence("app:main")
    assert marker["rule"] == "source_pattern"
