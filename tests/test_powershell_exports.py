"""PowerShell script module exports bind specific declarations at specific sites."""

from pathlib import Path

import pytest

from trailmark.analysis.entrypoints import detect_entrypoints
from trailmark.parse import parse_directory
from trailmark.query.api import QueryEngine
from trailmark.source_policy import SourcePolicy, SourceRoot

pytestmark = pytest.mark.mutation_fast

_DEFAULT = "powershell.implicit_export"
_EXPLICIT = "powershell.export"


def _engine(root: Path, source: str, suffix: str = "psm1") -> QueryEngine:
    (root / f"app.{suffix}").write_text(source + "\n")
    return QueryEngine.from_directory(str(root), language="powershell", strict=True)


def _exports(engine: QueryEngine, rule: str = _DEFAULT) -> list[dict]:
    return [fact for fact in engine.entrypoint_evidence() if fact["rule"] == rule]


def test_default_export_requires_a_script_module_and_leaves_activation_open(tmp_path: Path) -> None:
    source = "function Start-App { Write-Output okay }"
    script = tmp_path / "script"
    script.mkdir()
    assert not _exports(_engine(script, source, "ps1"))

    module = tmp_path / "module"
    module.mkdir()
    engine = _engine(module, "# heading\n  " + source)
    assert not engine.attack_surface()
    (fact,) = _exports(engine)
    assert fact["node_id"] == "app:Start-App"
    assert fact["symbol"] == "Start-App"
    assert fact["source_id"] == "app"
    assert (fact["basis"], fact["binding"], fact["reported"]) == ("declaration", "resolved", False)
    assert fact["unresolved"] == ["manifest_exports", "import_selection", "runtime_activation"]
    assert fact["location"] == {
        "file_path": str(module / "app.psm1"),
        "start_line": 2,
        "end_line": 2,
        "start_col": 2,
        "end_col": 2 + len(source),
    }
    assert engine.entrypoint_candidates("Start-App") == [fact]
    restored = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    assert _exports(restored) == [fact]
    graph = parse_directory(str(module), language="powershell")
    edges = list(graph.edges)
    assert not detect_entrypoints(graph, str(module))
    assert not detect_entrypoints(graph, str(module))
    assert graph.edges == edges
    assert _exports(QueryEngine.from_graph(graph)) == [fact]

    hidden = _engine(module, source + "\nExport-ModuleMember")
    assert not _exports(hidden)
    assert not hidden.attack_surface()


def test_direct_functions_filters_and_scoped_names(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        """# Export-ModuleMember
function Visible {
    function Nested {}
    Export-ModuleMember -Function Nested
}
filter Convert-Thing { $_ }
function _Helper {}
function private:Hidden {}
function script:Scoped {}
function local:Here {}
function global:Outside {}
class Other { [void] Run() {} }
""",
    )
    assert not engine.attack_surface()
    assert [(f["symbol"], f["node_id"], f["location"]["start_line"]) for f in _exports(engine)] == [
        ("Visible", "app:Visible", 2),
        ("Convert-Thing", "app:Convert-Thing", 6),
        ("_Helper", "app:_Helper", 7),
        ("Hidden", "app:private.Hidden", 8),
        ("Scoped", "app:script.Scoped", 9),
        ("Here", "app:local.Here", 10),
    ]


@pytest.mark.parametrize(
    "setup",
    [
        "export-modulemember -Alias Thing",
        "Export-ModuleMember -Function $name",
        "Export-ModuleMember -Function *",
        "Export-ModuleMember -Function Missing",
        "Microsoft.PowerShell.Core\\Export-ModuleMember",
        '& "Export-ModuleMember"',
        "if ($enabled) { Export-ModuleMember }",
        "Set-Alias Limit Export-ModuleMember\nLimit",
        "Remove-Item Function:Start-App",
        ". ./more.ps1",
        "Install-Exports",
    ],
)
def test_explicit_or_dynamic_setup_prevents_default_candidates(tmp_path: Path, setup: str) -> None:
    engine = _engine(tmp_path, "function Start-App {}\n" + setup + "\nfunction Late {}")
    assert not _exports(engine)
    assert not engine.attack_surface()


def test_export_command_shadow_and_module_qualification(tmp_path: Path) -> None:
    source = "function Export-ModuleMember {}\nfunction F {}\n"
    command = "Export-ModuleMember -Function F"
    shadowed = _engine(tmp_path, source + command)
    assert not shadowed.attack_surface()
    assert {f["node_id"] for f in _exports(shadowed)} == {"app:F", "app:Export-ModuleMember"}
    qualified = _engine(tmp_path, source + "Microsoft.PowerShell.Core\\" + command)
    assert not _exports(qualified)
    assert [f["node_id"] for f in _exports(qualified, _EXPLICIT)] == ["app:F"]
    custom = source.replace(
        "Member {}", "Member { Microsoft.PowerShell.Core\\Export-ModuleMember }"
    )
    assert not _exports(_engine(tmp_path, custom + command))


def test_alias_destination_can_hide_the_export_command(tmp_path: Path) -> None:
    source = "function F {}\n"
    command = "\nExport-ModuleMember -Function F"
    ordinary = _engine(tmp_path, source + "Set-Alias S F" + command)
    assert [f["node_id"] for f in _exports(ordinary, _EXPLICIT)] == ["app:F"]
    hidden = _engine(tmp_path, source + "Set-Alias -Value F -Name Export-ModuleMember" + command)
    assert not hidden.attack_surface()
    assert not _exports(hidden)


def test_function_provider_removal_breaks_redeclaration_identity(tmp_path: Path) -> None:
    source = "function X {}\nExport-ModuleMember -Function X\n"
    removed = _engine(tmp_path, source + "Remove-Item Function:X\nfunction X {}")
    assert [f["node_id"] for f in _exports(removed, _EXPLICIT)] == ["app:X"]
    for replacement in ("Set-Item Function:X { 'new' }", "if ($enabled) { function X {} }"):
        assert not _engine(tmp_path, source + replacement).attack_surface()


def test_implicit_exports_follow_last_direct_binding_by_scope(tmp_path: Path) -> None:
    source = """function Start-App {}
function script:start-app {}
function global:Start-App {}
filter Format-App {}
function FORMAT-App {}
"""
    facts = _exports(_engine(tmp_path, source))
    assert [(f["node_id"], f["location"]["start_line"]) for f in facts] == [
        ("app:script.start-app", 2),
        ("app:FORMAT-App", 5),
    ]


def test_redeclaring_an_export_updates_reachability_but_preserves_its_site(tmp_path: Path) -> None:
    start = "function Stale {}\nfunction Active {}\nfunction Start-App { Stale }\n"
    command = "Export-ModuleMember -Function Start-App"
    before = _engine(tmp_path, start + command)
    assert before.entrypoint_paths_to("Stale") == [["app:Start-App", "app:Stale"]]
    after = _engine(tmp_path, start + command + "\nfunction Start-App { Active }")
    current = f"app:Start-App@{len(start) + len(command) + 1}"
    assert [entry["node_id"] for entry in after.attack_surface()] == [current]
    assert after.entrypoint_paths_to("Active") == [[current, "app:Active"]]
    assert not after.entrypoint_paths_to("Stale")
    assert not _exports(after)
    (fact,) = _exports(after, _EXPLICIT)
    assert (fact["node_id"], fact["reported"]) == (current, True)
    assert fact["location"] == {
        "file_path": str(tmp_path / "app.psm1"),
        "start_line": 4,
        "end_line": 4,
        "start_col": 0,
        "end_col": len(command),
    }
    restored = QueryEngine.from_snapshot(after.to_snapshot(), verify_sources=True)
    assert _exports(restored, _EXPLICIT) == [fact]


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        ("function", "function", "app:script.run"),
        ("filter", "filter", "app:script.run"),
        ("function", "filter", "app:Run"),
        ("filter", "function", "app:Run"),
    ],
)
def test_explicit_export_retains_command_identity(
    tmp_path: Path,
    first: str,
    second: str,
    expected: str,
) -> None:
    engine = _engine(
        tmp_path, f"{first} Run {{}}\nExport-ModuleMember -Function Run\n{second} script:run {{}}"
    )
    assert [f["node_id"] for f in _exports(engine, _EXPLICIT)] == [expected]
    assert not _exports(engine)


def test_registration_order_and_accumulation(tmp_path: Path) -> None:
    source = """Export-ModuleMember -Function Future
function Future {}
function Selected {}
function selected {}
Export-ModuleMember -Function Selected
function Private:More {}
Export-ModuleMember -Function SELECTED,More
Export-ModuleMember
"""
    engine = _engine(tmp_path, source)
    assert not _exports(engine)
    assert {(f["node_id"], f["location"]["start_line"]) for f in _exports(engine, _EXPLICIT)} == {
        ("app:selected", 5),
        ("app:selected", 7),
        ("app:Private.More", 7),
    }
    assert {f["node_id"] for f in engine.attack_surface()} == {"app:selected", "app:Private.More"}


def test_source_roots_and_manifests_do_not_transfer_exports(tmp_path: Path) -> None:
    roots = []
    for name in ("one", "two", "excluded"):
        directory = tmp_path / name
        directory.mkdir()
        source = "function Start-App {}\n"
        if name == "one":
            source += "Export-ModuleMember\n"
        (directory / "app.psm1").write_text(source)
        (directory / "app.psd1").write_text(
            "@{RootModule='app.psm1';ModuleVersion='1.0';FunctionsToExport=@()}\n"
        )
        roots.append(SourceRoot(str(directory), name))
    policy = SourcePolicy(tuple(roots[:2]))
    engine = QueryEngine.from_directory(str(tmp_path), language="powershell", source_policy=policy)
    (fact,) = _exports(engine)
    assert (fact["source_id"], fact["node_id"]) == ("two::app", "two::app:Start-App")
    assert fact["location"]["file_path"] == str(tmp_path / "two/app.psm1")
    assert "manifest_exports" in fact["unresolved"]
    assert not engine.attack_surface()

    config = tmp_path / "two/.trailmark"
    config.mkdir()
    (config / "entrypoints.toml").write_text('[[entrypoint]]\nnode="app:Start-App"\nkind="api"\n')
    tagged = QueryEngine.from_directory(str(tmp_path), language="powershell", source_policy=policy)
    assert [row["node_id"] for row in tagged.attack_surface()] == ["two::app:Start-App"]
    (reported,) = _exports(tagged)
    assert reported == {**fact, "reported": True}
    assert not tagged.entrypoint_candidates("two::app:Start-App")
