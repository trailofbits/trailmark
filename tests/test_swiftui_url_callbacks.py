"""SwiftUI open URL methods and closures bind at their own source locations."""

from pathlib import Path

import pytest

from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _scan(root: Path, source: str) -> QueryEngine:
    (root / "Screen.swift").write_text(source)
    q = QueryEngine.from_directory(str(root), language="swift")
    assert not q.parse_diagnostics()
    return q


def _registrations(q: QueryEngine) -> list[dict]:
    return [r for r in q.entrypoint_evidence() if r["rule"] == "swiftui.open_url"]


@pytest.mark.parametrize(
    "handler",
    [
        "{ url in self.open(url) }",
        "(perform: { url in self.open(url) })",
        "(perform: ({ url in self.open(url) }))",
    ],
)
def test_explicit_and_trailing_closures_keep_body_ownership(tmp_path: Path, handler: str) -> None:
    prefix = '    var body: some View { Text("Watch").onOpenURL'
    line = prefix + handler + " }"
    q = _scan(
        tmp_path,
        f"""import SwiftUI
struct Screen: View {{
    func open(_ url: URL) {{}}
{line}
}}
""",
    )
    col = len(prefix)
    target = f"Screen:Screen.$lambda@4_{col + handler.index('{')}"
    for engine in (q, QueryEngine.from_snapshot(q.to_snapshot(), verify_sources=True)):
        assert [r["node_id"] for r in engine.attack_surface()] == [target]
        (registration,) = _registrations(engine)
        assert (registration["node_id"], registration["binding"], registration["reported"]) == (
            target,
            "resolved",
            True,
        )
        assert registration["unresolved"] == ["runtime_activation"]
        assert registration["location"] == {
            "file_path": str(tmp_path / "Screen.swift"),
            "start_line": 4,
            "end_line": 4,
            "start_col": col,
            "end_col": col + len(handler),
        }
        assert engine.entrypoint_paths_to("Screen.open") == [[target, "Screen:Screen.open"]]


@pytest.mark.parametrize(
    ("expression", "method"),
    [
        ("open", "open"),
        ("(( /* choice */ open ))", "open"),
        ("(self.spare)", "spare"),
    ],
)
def test_grouped_method_follows_the_named_owner(
    tmp_path: Path, expression: str, method: str
) -> None:
    suffix = f"(perform: {expression})"
    prefix = '    var body: some View { Text("Watch").onOpenURL'
    q = _scan(
        tmp_path,
        f"""import SwiftUI
struct Screen: SwiftUI.View {{
    func open(_ url: URL) {{}}
    func spare(_ url: Foundation.URL) {{}}
{prefix}{suffix} }}
}}
""",
    )
    owner = "Screen:Screen." + method
    assert [r["node_id"] for r in q.attack_surface()] == [owner]
    (mark,) = _registrations(q)
    assert (mark["node_id"], mark["location"]["start_col"], mark["location"]["end_col"]) == (
        owner,
        len(prefix),
        len(prefix + suffix),
    )
    assert not q.callers_of(owner)


@pytest.mark.parametrize(
    "form", ["(perform: open)", " { url in open(url) }", "(perform: { url in open(url) })"]
)
def test_local_receiver_method_is_not_a_swiftui_modifier(tmp_path: Path, form: str) -> None:
    for receiver, expected in [("Preview()", False), ('Text("Preview")', True)]:
        q = _scan(
            tmp_path,
            f"""import SwiftUI
struct Screen: View {{
    func open(_ url: URL) {{}}
    var body: some View {{ {receiver}.onOpenURL{form} }}
}}
struct Preview {{
    func onOpenURL(perform action: (URL) -> Void) -> Text {{ Text("Preview") }}
}}
""",
        )
        if not expected:
            assert not q.attack_surface()
            assert not _registrations(q)
            continue
        target = "Screen:Screen.open"
        if "{" in form:
            col = len(f"    var body: some View {{ {receiver}.onOpenURL") + form.index("{")
            target = f"Screen:Screen.$lambda@4_{col}"
        assert [r["node_id"] for r in q.attack_surface()] == [target]
        assert [r["node_id"] for r in _registrations(q)] == [target]


def test_real_view_with_unrelated_method_accepts_the_modifier(tmp_path: Path) -> None:
    q = _scan(
        tmp_path,
        """import SwiftUI
struct Screen: View {
    func open(_ url: URL) {}
    var body: some View { Preview().onOpenURL(perform: (open)) }
}
struct Preview: View {
    var body: some View { Text("Preview") }
    func onOpenURL(_ number: Int) {}
}
""",
    )
    assert [r["node_id"] for r in _registrations(q)] == ["Screen:Screen.open"]


def test_grouped_references_respect_ambiguity_and_local_names(tmp_path: Path) -> None:
    q = _scan(
        tmp_path,
        """import SwiftUI
struct Screen: View {
    func open(_ url: URL) {}
    func spare(_ url: URL) {}
    func spare(_ number: Int) {}
    var body: some View {
        let open: (URL) -> Void = self.spare
        return Text("Preview")
            .onOpenURL(perform: (open))
            .onOpenURL(perform: (spare))
            .onOpenURL(perform: (self.open))
    }
}
""",
    )
    assert [(r["node_id"], r["location"]["start_line"]) for r in _registrations(q)] == [
        ("Screen:Screen.open", 11)
    ]


@pytest.mark.parametrize(
    "argument",
    [
        "other: { url in open(url) }",
        "perform: (open, open)",
        "perform: (open,)",
        "perform: (flag ? open : open)",
    ],
)
def test_other_labels_tuples_and_computations_do_not_pick_a_handler(
    tmp_path: Path, argument: str
) -> None:
    q = _scan(
        tmp_path,
        f"""import SwiftUI
struct Screen: View {{
    func open(_ url: URL) {{}}
    var body: some View {{ Text("Watch").onOpenURL({argument}) }}
}}
""",
    )
    assert not q.attack_surface()
    assert not _registrations(q)
