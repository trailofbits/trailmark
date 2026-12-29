"""Apple event handlers must be eligible for instance dispatch."""

from pathlib import Path

import pytest

from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _check(
    tmp_path: Path, language: str, file: str, source: str, expected: str, method: str, line: int
) -> None:
    path = tmp_path / file
    path.write_text(source)
    q = QueryEngine.from_directory(str(tmp_path), language=language)
    assert not q.parse_diagnostics()
    for engine in (q, QueryEngine.from_snapshot(q.to_snapshot(), verify_sources=True)):
        tags = engine.attack_surface()
        assert [(t["node_id"], t["kind"], t["trust_level"], t["asset_value"]) for t in tags] == [
            (expected, "api", "untrusted_external", "high")
        ]
        (m,) = engine.entrypoint_evidence()
        assert (m["node_id"], m["rule"], m["unresolved"]) == (
            expected,
            "source_pattern",
            ["runtime_activation"],
        )
        start = source.splitlines()[line - 1].index(method)
        assert m["location"] == {
            "file_path": str(path),
            "start_line": line,
            "end_line": line,
            "start_col": start,
            "end_col": start + len(method),
        }


@pytest.mark.parametrize(
    ("selector", "signature"),
    [
        (
            "applicationDidFinishLaunching:",
            "(void)applicationDidFinishLaunching:(NSNotification *)event {}",
        ),
        (
            "application:openFiles:",
            "(void)application:(NSApplication *)app openFiles:(NSArray *)files {}",
        ),
        (
            "application:openURL:options:",
            "(BOOL)application:(UIApplication *)app openURL:(NSURL *)url "
            "options:(NSDictionary *)options { return YES; }",
        ),
        (
            "scene:openURLContexts:",
            "(void)scene:(UIScene *)scene openURLContexts:(NSSet *)contexts {}",
        ),
    ],
)
def test_objc_class_selector_does_not_hide_or_duplicate_the_instance_callback(
    tmp_path: Path, selector: str, signature: str
) -> None:
    for first, second, line in (("-", "+", 2), ("+", "-", 3)):
        _check(
            tmp_path,
            "objc",
            "App.m",
            f"@implementation Delegate\n{first} {signature}\n{second} {signature}\n@end\n",
            rf"App\.m:Delegate.{selector}",
            "- " + signature,
            line,
        )


@pytest.mark.parametrize(
    ("protocol", "signature"),
    [
        ("NSApplicationDelegate", "applicationDidFinishLaunching(_ event: Notification) {}"),
        (
            "NSApplicationDelegate",
            "application(_ app: NSApplication, openFiles files: [String]) {}",
        ),
        (
            "UIApplicationDelegate",
            "application(_ app: UIApplication, open url: URL, "
            "options: [UIApplication.OpenURLOptionsKey: Any]) -> Bool { true }",
        ),
        (
            "UISceneDelegate",
            "scene(_ scene: UIScene, openURLContexts contexts: Set<UIOpenURLContext>) {}",
        ),
    ],
)
@pytest.mark.parametrize("modifier", ["static", "class", "@objc class", "@MainActor @nonobjc"])
def test_swift_delegate_requires_an_objc_visible_instance_method(
    tmp_path: Path, protocol: str, signature: str, modifier: str
) -> None:
    framework = "AppKit" if protocol.startswith("NS") else "UIKit"
    for owner, other in (("First", "Second"), ("Second", "First")):
        method = "@MainActor @objc func " + signature
        source = f"""import {framework}
@MainActor class {other}: NSObject, {protocol} {{
    {modifier} func {signature}
}}
@MainActor class {owner}: NSObject, {protocol} {{
    {method}
}}
"""
        _check(
            tmp_path,
            "swift",
            "App.swift",
            source,
            "App:" + owner + "." + signature.partition("(")[0],
            method,
            6,
        )


def test_static_main_keeps_independent_startup(tmp_path: Path) -> None:
    (tmp_path / "App.swift").write_text("""import AppKit
@main class Launch: NSObject, NSApplicationDelegate {
    static func main() {}
    static func applicationDidFinishLaunching(_ event: Notification) {}
}
""")
    q = QueryEngine.from_directory(str(tmp_path), language="swift")
    assert q.parse_diagnostics() == []
    assert [s["node_id"] for s in q.attack_surface()] == ["App:Launch.main"]
