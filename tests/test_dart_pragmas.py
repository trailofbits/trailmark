"""Dart VM callbacks require an enabled dart:core pragma on the owning declaration."""

from pathlib import Path

import pytest

from trailmark.analysis.entrypoints import detect_entrypoints
from trailmark.parse import parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _engine(root: Path, source: str) -> QueryEngine:
    (root / "app.dart").write_text(source)
    engine = QueryEngine.from_directory(str(root), "dart", strict=True)
    assert engine.parse_diagnostics() == []
    return engine


@pytest.mark.parametrize(
    ("header", "enabled"),
    [
        ("", False),
        ("// @dart=3.7\n", False),
        ("// @dart=3.6\n", True),
        ("// @dart=2.12\n", True),
        ("// @dart=2.11\n", False),
        ("// @dart=3.7\n// @dart=3.6\n", False),
        ("// @dart=3.6\n// @dart=3.7\n", True),
        ("#!/usr/bin/dart\n/* header */\n// @dart = 3.6\n", True),
        ("/// @dart=3.6\n", False),
        ("/*\n// @dart=3.6\n*/\n", False),
        ("// @dart=3.6.0\n", False),
        ("// @dart=3.6 // old\n", False),
        ("library actor;\n// @dart=3.6\n", False),
    ],
)
def test_wildcard_import_obeys_the_leading_language_version(
    tmp_path: Path, header: str, enabled: bool
) -> None:
    engine = _engine(
        tmp_path,
        header + "import 'dart:core' as _;\n@_.pragma('vm:entry-point')\nvoid callback() {}\n",
    )
    assert engine._store.find_node_id("callback") == "app:callback"
    expected = ["app:callback"] if enabled else []
    assert [e["node_id"] for e in engine.attack_surface()] == expected
    assert [e["node_id"] for e in engine.entrypoint_evidence()] == expected
    assert engine.entrypoint_candidates() == []


def test_wildcard_import_leaves_real_receiver_and_other_prefix_alone(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        """import 'dart:core' show String;
import 'dart:core' as _;
import r'dart:core' as __ show pragma;
class Guest {
  const Guest();
  String pragma(String text) => text;
}
class Host {
  static const _ = Guest();
  static String read() => _.pragma('vm:entry-point');
  @__.pragma('vm:entry-point')
  static void active() {}
}
""",
    )
    assert engine._store.find_node_id("Host.read") == "app:Host.read"
    [entry] = engine.attack_surface()
    assert entry["node_id"] == "app:Host.active"
    [fact] = engine.entrypoint_evidence()
    assert fact["node_id"] == entry["node_id"]
    assert fact["location"]["start_line"] == 12
    assert fact["unresolved"] == ["runtime_activation"]


@pytest.mark.parametrize(
    "marker",
    [
        "@pragma('vm:entry-point')",
        "@pragma('vm:entry-point', true)",
        '@pragma("vm:entry-point", null)',
        "@pragma('vm:entry-point', 'call')",
        "@pragma(r'vm:entry-point', r'get')",
        "@pragma( /* name */ 'vm:entry-point' /* value */, true, )",
        "@pragma('vm:' /* join */ 'entry-point', !(false))",
        "@pragma('vm:entry-point', false || true)",
        "@pragma('vm:entry-point', true && true)",
    ],
)
def test_enabled_marker_moves_with_its_function(tmp_path: Path, marker: str) -> None:
    for target in ("first", "second"):
        src = "".join(
            (marker + "\n" if name == target else "") + f"void {name}() {{}}\n"
            for name in ("first", "second")
        )
        engine = _engine(tmp_path, src)
        [entry] = engine.attack_surface()
        assert entry["node_id"] == "app:" + target
        assert (entry["kind"], entry["trust_level"], entry["asset_value"]) == (
            "api",
            "untrusted_external",
            "high",
        )
        [fact] = engine.entrypoint_evidence()
        assert fact["node_id"] == "app:" + target
        assert (fact["rule"], fact["unresolved"]) == ("source_pattern", ["runtime_activation"])
        assert fact["location"]["start_line"] == (2 if target == "first" else 3)
        assert engine.entrypoint_candidates() == []


@pytest.mark.parametrize(
    "marker",
    [
        "@pragma('vm:entry-point', false)",
        "@pragma('vm:entry-point', /* disabled */ false)",
        "@pragma('vm:entry-point', ((false)))",
        "@pragma('vm:entry-point', !true)",
        "@pragma('vm:entry-point', true && false)",
        "@pragma('vm:entry-point', false || false)",
        "@pragma('vm:entry-points', true)",
        "@pragma('other', 'vm:entry-point')",
        "@pragma('vm:entry-point', 'invalid')",
        "// @pragma('vm:entry-point')",
    ],
)
def test_disabled_or_unrelated_marker_has_no_effect(tmp_path: Path, marker: str) -> None:
    engine = _engine(tmp_path, marker + "\nvoid callback() {}\n")
    assert engine._store.find_node_id("callback") == "app:callback"
    assert engine.attack_surface() == []
    assert engine.entrypoint_evidence() == []


def test_file_constants_and_method_ownership(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        """const name = 'vm:entry-point', enabled = true;
@pragma(name, enabled)
void active() {}
@pragma(name, disabled)
void ignored() {}
const bool disabled = false;
class Host {
  @pragma('vm:entry-point')
  static void run() {}
  static void helper() {}
}
""",
    )
    assert {entry["node_id"] for entry in engine.attack_surface()} == {"app:active", "app:Host.run"}
    assert engine.entrypoint_evidence("ignored") == []


@pytest.mark.parametrize(
    "shadow",
    [
        "class pragma { const pragma(String value); }",
        "typedef pragma = Local; class Local { const Local(String value); }",
        "import 'local.dart' show pragma;",
    ],
)
def test_explicit_shadow_prevents_implicit_core_match(tmp_path: Path, shadow: str) -> None:
    (tmp_path / "local.dart").write_text("class pragma { const pragma(String value); }")
    engine = _engine(tmp_path, shadow + "\n@pragma('vm:entry-point')\nvoid callback() {}\n")
    assert engine.attack_surface() == []
    assert engine.entrypoint_evidence() == []


def test_file_constants_do_not_override_class_scope(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        """const enabled = true;
class Host {
  static const enabled = false;
  @pragma('vm:entry-point', enabled)
  static void run() {}
}
""",
    )
    assert engine.attack_surface() == []
    [site] = engine.entrypoint_candidates("Host.run")
    assert site["unresolved"] == ["unsupported_expression", "runtime_activation"]


def test_negated_build_constant_keeps_the_build_dependency(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        """const enabled = bool.fromEnvironment('feature');
@pragma('vm:entry-point', !enabled)
void callback() {}
""",
    )
    assert engine.attack_surface() == []
    [site] = engine.entrypoint_candidates("callback")
    assert site["unresolved"] == ["build_condition", "runtime_activation"]


@pytest.mark.parametrize(
    "replacement",
    [
        "class pragma { const pragma(String value); }",
        "import 'local.dart' show pragma;",
        "import 'dart:core' hide pragma;",
    ],
)
def test_explicit_core_prefix_is_independent_of_unqualified_pragma(
    tmp_path: Path, replacement: str
) -> None:
    (tmp_path / "local.dart").write_text("class pragma { const pragma(String value); }")
    source = (
        """import 'dart:core' as vm show pragma;
"""
        + replacement
        + """
@vm.pragma('vm:entry-point')
void real() {}
@pragma('vm:entry-point')
void unrelated() {}
"""
    )
    engine = _engine(tmp_path, source)
    assert [e["node_id"] for e in engine.attack_surface()] == ["app:real"]
    assert engine.entrypoint_evidence("unrelated") == []


@pytest.mark.parametrize(
    "directive",
    [
        "import 'local.dart' as vm;",
        "import 'dart:core' as vm hide pragma;",
        "import 'dart:core' as vm show String;",
        "import 'dart:core' as other;",
    ],
)
def test_non_core_or_invisible_pragma_prefix(tmp_path: Path, directive: str) -> None:
    source = directive + "\n@vm.pragma('vm:entry-point')\nvoid callback() {}\n"
    engine = _engine(tmp_path, source)
    assert engine.attack_surface() == []
    assert engine.entrypoint_evidence() == []


@pytest.mark.parametrize(
    ("option", "reason"),
    [
        ("const bool.fromEnvironment('release')", "build_condition"),
        ("!bool.fromEnvironment('dart.vm.product')", "build_condition"),
        ("3 > 2", "unsupported_expression"),
        ("externalFlag", "unsupported_expression"),
        ("false && true || true", "unsupported_expression"),
    ],
)
def test_unknown_pragma_value_keeps_only_source_evidence(
    tmp_path: Path, option: str, reason: str
) -> None:
    marker = f"@pragma('vm:entry-point', {option})"
    engine = _engine(tmp_path, "void before() {}\n" + marker + "\nvoid callback() {}\n")
    assert engine.attack_surface() == []
    [site] = engine.entrypoint_candidates("callback")
    assert (site["rule"], site["basis"]) == ("dart.vm_entry_point", "declaration")
    assert (site["binding"], site["node_id"], site["reported"]) == (
        "resolved",
        "app:callback",
        False,
    )
    assert site["location"] == {
        "file_path": str(tmp_path / "app.dart"),
        "start_line": 2,
        "end_line": 2,
        "start_col": 0,
        "end_col": len(marker),
    }
    assert site["unresolved"] == [reason, "runtime_activation"]
    replay = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    assert replay.entrypoint_candidates() == [site]
    graph = parse_file(str(tmp_path / "app.dart"), "dart", strict=True)
    for _ in range(2):
        assert detect_entrypoints(graph, str(tmp_path)) == {}
        assert list(graph.entrypoint_evidence) == [site["id"]]
