"""Recognize the source type that receives SwiftUI's default main implementation."""

from pathlib import Path

import pytest

from trailmark.parse import parse_directory
from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast

_SOURCE = """import SwiftUI
@main
struct Runner: App {
    var body: some Scene { WindowGroup { Example() } }
}
struct Example: View {
    var body: some View { Text("Hello") }
}
"""


def _parse(root: Path, source: str) -> QueryEngine:
    (root / "Runner.swift").write_text(source)
    engine = QueryEngine.from_directory(str(root), language="swift", strict=True)
    assert not engine.parse_diagnostics()
    return engine


def _startup(engine: QueryEngine) -> list[str]:
    return [e["node_id"] for e in engine.entrypoint_evidence() if e["rule"] == "swiftui.app"]


def test_default_main_is_evidence_on_the_source_type(tmp_path: Path) -> None:
    engine = _parse(tmp_path, _SOURCE)
    (entry,) = engine.attack_surface()
    assert entry["node_id"] == "Runner:Runner"
    assert entry["kind"] == "user_input"
    assert entry["trust_level"] == "untrusted_external"
    assert entry["asset_value"] == "high"
    assert _startup(engine) == ["Runner:Runner"]
    (site,) = [e for e in engine.entrypoint_evidence("Runner:Runner") if e["rule"] == "swiftui.app"]
    assert site["basis"] == "heuristic"
    assert site["symbol"] == "SwiftUI.App.main"
    assert site["reported"] and site["binding"] == "resolved"
    assert site["unresolved"] == ["protocol_conformance", "runtime_activation"]
    assert site["location"] == {
        "file_path": str(tmp_path / "Runner.swift"),
        "start_line": 2,
        "end_line": 2,
        "start_col": 0,
        "end_col": 5,
    }
    graph = parse_directory(str(tmp_path), language="swift", strict=True)
    assert "Runner:Runner.main" not in graph.nodes
    assert "Runner:Runner.$main" not in graph.nodes
    assert not engine.call_sites("Runner:Runner")
    restored = QueryEngine.from_snapshot(engine.to_snapshot())
    assert restored.entrypoint_evidence() == engine.entrypoint_evidence()
    ordinary = _parse(tmp_path, _SOURCE.replace("@main", "// @main"))
    assert not ordinary.attack_surface()
    assert not _startup(ordinary)
    diff = ordinary.diff_against(restored)["entrypoints"]
    assert not diff["added"] and not diff["modified"]
    assert [e["id"] for e in diff["removed"]] == ["Runner:Runner"]


@pytest.mark.parametrize("name", ["App", "SwiftUI.App"])
@pytest.mark.parametrize(
    "prefix", ["import SwiftUI", "@preconcurrency import SwiftUI", "import protocol SwiftUI.App"]
)
def test_startup_needs_no_closure_or_method(tmp_path: Path, name: str, prefix: str) -> None:
    source = f"{prefix}\n@MainActor @main struct Runner: {name} {{}}"
    (tmp_path / "Body.swift").write_text(
        'import SwiftUI\nextension Runner { var body: some Scene { WindowGroup { Text("ok") } } }'
    )
    assert _startup(_parse(tmp_path, source)) == ["Runner:Runner"]


def test_explicit_method_takes_precedence_in_the_type_and_an_extension(tmp_path: Path) -> None:
    main = "static func main() {}"
    engine = _parse(tmp_path, _SOURCE.replace("App {", f"App {{\n    {main}"))
    assert not _startup(engine)
    (entry,) = engine.attack_surface()
    assert entry["node_id"] == "Runner:Runner.main"
    assert entry["trust_level"] == "untrusted_external"
    (tmp_path / "Startup.swift").write_text(f"extension Runner {{ {main} }}")
    moved = _parse(tmp_path, _SOURCE)
    assert not _startup(moved)
    assert [e["node_id"] for e in moved.attack_surface()] == ["Runner:Runner.main"]
    (tmp_path / "Startup.swift").write_text(f"struct Other {{ {main} }}")
    supplied = _parse(tmp_path, _SOURCE + "extension App { static var count: Int { 42 } }")
    assert _startup(supplied) == ["Runner:Runner"]
    assert [entry["node_id"] for entry in supplied.attack_surface()] == ["Runner:Runner"]


@pytest.mark.parametrize(
    "shadow", ["protocol App {}", "typealias App = Other", "class App {}", "enum App {}"]
)
def test_shadowed_app_requires_qualification(tmp_path: Path, shadow: str) -> None:
    assert not _startup(_parse(tmp_path, _SOURCE + shadow))
    sibling = tmp_path / "Neighbor.swift"
    sibling.write_text(shadow)
    assert not _startup(_parse(tmp_path, _SOURCE))
    assert _startup(_parse(tmp_path, _SOURCE.replace(": App", ": SwiftUI.App"))) == [
        "Runner:Runner"
    ]
    sibling.write_text("private " + shadow)
    assert _startup(_parse(tmp_path, _SOURCE)) == ["Runner:Runner"]


@pytest.mark.parametrize(
    "source",
    [
        _SOURCE.replace("import SwiftUI", "// import SwiftUI"),
        _SOURCE.replace("import SwiftUI", "import struct SwiftUI.Text"),
        _SOURCE.replace("import SwiftUI", "import class SwiftUI.App"),
        _SOURCE.replace("import SwiftUI", "import SwiftUIExtras"),
        _SOURCE.replace("App {", "Other.App {"),
        _SOURCE.replace("App {", "View {"),
        _SOURCE.replace("@main", "@MainActor"),
        _SOURCE.replace("@main", "@mainly"),
        _SOURCE.replace(": App", ": SwiftUI.App") + "enum SwiftUI { protocol App {} }",
        _SOURCE + "import protocol Other.App",
    ],
)
def test_unrelated_names_and_imports_do_not_supply_startup(tmp_path: Path, source: str) -> None:
    engine = _parse(tmp_path, source)
    assert not _startup(engine)
    assert not engine.attack_surface()


def _main_names(engine: QueryEngine) -> set[str]:
    return {e["node_id"] for e in engine.entrypoint_evidence() if e["rule"] == "main_name"}


@pytest.mark.parametrize(
    "extra",
    ["func main() {}", "class Helper { class func main() {} }", "struct Helper { func main() {} }"],
)
def test_selected_startup_filters_only_local_swift_candidates(tmp_path: Path, extra: str) -> None:
    (tmp_path / "Other.swift").write_text(extra)
    another = tmp_path / "Sibling"
    another.mkdir()
    (another / "CLI.swift").write_text("struct Helper { static func main() {} }")
    source = "@main enum Runner { static func main() {} }\n"
    direct = _parse(tmp_path, source)
    assert _main_names(direct) == {"Runner:Runner.main", "Sibling.CLI:Helper.main"}
    assert {e["node_id"] for e in direct.attack_surface()} == _main_names(direct)
    assert {e["rule"] for e in direct.entrypoint_evidence("Runner:Runner.main")} == {
        "main_name",
        "source_pattern",
    }
    default = _parse(tmp_path, _SOURCE)
    assert _startup(default) == ["Runner:Runner"]
    assert _main_names(default) == {"Sibling.CLI:Helper.main"}
    assert {e["node_id"] for e in default.attack_surface()} == {
        "Runner:Runner",
        "Sibling.CLI:Helper.main",
    }


def test_real_main_keeps_its_extension_site_and_owner(tmp_path: Path) -> None:
    (tmp_path / "Other.swift").write_text("struct Other { static func main() {} }")
    method = "static func main() {}"
    extension = tmp_path / "Extension.swift"
    extension.write_text(f"extension Runner {{ {method} }}")
    engine = _parse(tmp_path, "@main struct Runner {}\n")
    assert [e["node_id"] for e in engine.attack_surface()] == ["Runner:Runner.main"]
    (evidence,) = engine.entrypoint_evidence()
    assert (evidence["rule"], evidence["node_id"]) == ("main_name", "Runner:Runner.main")
    assert evidence["location"] == {
        "file_path": str(extension),
        "start_line": 1,
        "start_col": 19,
        "end_line": 1,
        "end_col": 19 + len(method),
    }
    assert QueryEngine.from_snapshot(engine.to_snapshot()).entrypoint_evidence() == [evidence]

    extension.write_text("extension Runner { func main() {} }")
    unresolved = _parse(tmp_path, "@main struct Runner {}\n")
    assert _main_names(unresolved) == {"Runner:Runner.main", "Other:Other.main"}


def test_only_zero_argument_type_method_claims_launch(tmp_path: Path) -> None:
    engine = _parse(
        tmp_path,
        """@main struct Runner {
    static func main(_ n: Int) {}
    static func main() {}
}
""",
    )
    assert [(e["node_id"], e["trust_level"]) for e in engine.attack_surface()] == [
        ("Runner:Runner.main@3_4", "untrusted_external")
    ]
    assert {
        (e["rule"], e["node_id"], e["location"]["start_line"]) for e in engine.entrypoint_evidence()
    } == {
        ("main_name", "Runner:Runner.main@3_4", 3),
        ("source_pattern", "Runner:Runner.main@3_4", 3),
    }
    assert not engine.entrypoint_evidence("Runner:Runner.main@2_4")


def test_startup_uncertainty_leaves_other_candidates_in_place(tmp_path: Path) -> None:
    source = "struct Other { static func main() {} }\n"
    helper = tmp_path / "Other.swift"
    helper.write_text(source)
    unresolved = _parse(tmp_path, "@main struct Runner: ExternalApp {}\n")
    assert _main_names(unresolved) == {"Other:Other.main"}
    helper.write_text("@main " + source + "func main() {}\n")
    ambiguous = _parse(tmp_path, _SOURCE)
    assert _main_names(ambiguous) == {"Other:Other.main", "Other:main"}
    assert _startup(ambiguous) == ["Runner:Runner"]


def test_separate_extension_does_not_set_startup_for_a_different_directory(tmp_path: Path) -> None:
    other = tmp_path / "Other"
    other.mkdir()
    (other / "Extra.swift").write_text("extension Runner { static func main() {} }\nfunc main() {}")
    engine = _parse(tmp_path, _SOURCE)
    assert _startup(engine) == ["Runner:Runner"]
    assert _main_names(engine) == {"Runner:Runner.main", "Other.Extra:main"}
