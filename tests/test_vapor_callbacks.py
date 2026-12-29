"""A Vapor registration names a method or closure without invoking it."""

from pathlib import Path

import pytest

from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _scan(root: Path, source: str) -> QueryEngine:
    (root / "App.swift").write_text(source)
    q = QueryEngine.from_directory(str(root), language="swift")
    assert not q.parse_diagnostics()
    return q


def _routes(q: QueryEngine) -> list[dict]:
    return [r for r in q.entrypoint_evidence() if r["rule"] == "vapor.route"]


def _registration(q: QueryEngine, target: str, line: int, call: str) -> None:
    assert [r["node_id"] for r in q.attack_surface()] == [target]
    (mark,) = _routes(q)
    assert mark["node_id"] == target and mark["binding"] == "resolved" and mark["reported"]
    assert mark["unresolved"] == ["runtime_activation"]
    loc = mark["location"]
    assert Path(loc["file_path"]).name == "App.swift"
    assert (loc["start_line"], loc["start_col"], loc["end_line"], loc["end_col"]) == (
        line,
        8,
        line,
        8 + len(call),
    )


@pytest.mark.parametrize(
    ("call", "handler"),
    [
        ('routes.get("users", use: ((show)))', "show"),
        ('routes.on(.POST, "users", use: (self.show))', "show"),
        ('routes.webSocket("room", onUpgrade: ready)', "ready"),
        ('routes.webSocket("room", onUpgrade: (( /* pick */ self.ready )))', "ready"),
        ('routes.webSocket("room", onUpgrade: spare)', "spare"),
    ],
)
def test_grouped_references_and_named_upgrades_bind_the_chosen_method_only(
    tmp_path: Path, call: str, handler: str
) -> None:
    q = _scan(
        tmp_path,
        f"""import Vapor
struct Users: Sendable {{
    func show(_ req: Request) -> String {{ "ok" }}
    func ready(_ req: Request, _ socket: WebSocket) {{}}
    func spare(_ req: Vapor.Request, _ socket: Vapor.WebSocket) async -> Void {{}}
    func install(_ routes: any RoutesBuilder) {{
        {call}
    }}
}}
struct Other {{
    func ready(_ req: Request, _ socket: WebSocket) {{}}
}}
""",
    )
    target = "App:Users." + handler
    for engine in (q, QueryEngine.from_snapshot(q.to_snapshot(), verify_sources=True)):
        _registration(engine, target, 7, call)
        assert not engine.callers_of(target)


@pytest.mark.parametrize(
    ("form", "body", "called"),
    [
        ('routes.get("a") {}', "{ req in self.show(req) }", "show"),
        ('routes.get("a", use: {})', "{ req in self.show(req) }", "show"),
        ('routes.get("a", use: {})', "{ self.show($0) }", "show"),
        ('routes.on(.GET, "a", use: (({})))', "{ req in self.show(req) }", "show"),
        ('routes.webSocket("a") {}', "{ req, ws in self.ready(req, ws) }", "ready"),
        ('routes.webSocket("a", onUpgrade: {})', "{ req, ws in self.ready(req, ws) }", "ready"),
    ],
)
def test_explicit_and_trailing_closures_keep_the_same_body_owner(
    tmp_path: Path, form: str, body: str, called: str
) -> None:
    call = form.format(body)
    q = _scan(
        tmp_path,
        f"""import Vapor
struct Users: Sendable {{
    func show(_ req: Request) -> String {{ "ok" }}
    func ready(_ req: Request, _ socket: WebSocket) {{}}
    func install(_ routes: Routes) {{
        {call}
    }}
}}
""",
    )
    col = 8 + call.index(body)
    target = f"App:Users.install.$lambda@6_{col}"
    _registration(q, target, 6, call)
    (declaration,) = [r for r in q.entrypoint_evidence() if r["rule"] == "source_pattern"]
    assert declaration["node_id"] == target
    assert (declaration["location"]["start_col"], declaration["location"]["end_col"]) == (
        col,
        col + len(body),
    )
    callee = "App:Users." + called
    assert q.entrypoint_paths_to(callee) == [[target, callee]]
    assert [r["id"] for r in q.callers_of(callee)] == [target]


@pytest.mark.parametrize(
    "declaration",
    [
        "func ready(_ req: Request) {}",
        "func ready(_ req: Request, _ ws: WebSocket, _ other: String) {}",
        "func ready(_ ws: WebSocket, _ req: Request) {}",
        "func ready(_ req: Request, _ ws: String) {}",
        "func ready(_ req: Request, _ ws: inout WebSocket) {}",
        "func ready(_ req: Request, _ ws: WebSocket...) {}",
        "func ready(_ req: Request, _ ws: WebSocket) throws {}",
        "func ready(_ req: Request, _ ws: WebSocket) -> Int { 0 }",
        "func ready(_ req: Request, _ ws: WebSocket?) {}",
        "func ready<WebSocket>(_ req: Request, _ ws: WebSocket) {}",
        "typealias WebSocket = String\n    func ready(_ req: Request, _ ws: WebSocket) {}",
        "func ready(_ req: Request, _ ws: WebSocket) {}\n    func ready(_ n: Int) {}",
    ],
)
def test_ambiguous_or_incompatible_upgrade_declarations_are_not_selected(
    tmp_path: Path, declaration: str
) -> None:
    q = _scan(
        tmp_path,
        f"""import Vapor
struct Users {{
    {declaration}
    func install(_ routes: Routes) {{
        routes.webSocket("room", onUpgrade: ready)
    }}
}}
""",
    )
    assert not _routes(q) and not q.attack_surface()


def test_local_binding_hides_bare_upgrade_but_not_explicit_self(tmp_path: Path) -> None:
    q = _scan(
        tmp_path,
        """import Vapor
struct Users: Sendable {
    func ready(_ req: Request, _ ws: WebSocket) {}
    func other(_ req: Request, _ ws: WebSocket) {}
    func install(_ routes: Routes) {
        let api = routes.grouped("api")
        let ready: @Sendable (Request, WebSocket) -> Void = self.other
        api.webSocket("a", onUpgrade: (ready))
        api.webSocket("b", onUpgrade: self.ready)
        api.webSocket("c", onUpgrade: (self.ready))
    }
}
""",
    )
    assert [(r["node_id"], r["location"]["start_line"]) for r in _routes(q)] == [
        ("App:Users.ready", 9),
        ("App:Users.ready", 10),
    ]
    assert [r["node_id"] for r in q.attack_surface()] == ["App:Users.ready"]


def test_labels_distinguish_request_and_upgrade_and_leave_tuples_opaque(tmp_path: Path) -> None:
    q = _scan(
        tmp_path,
        """import Vapor
struct Users {
    func show(_ req: Request) -> String { "ok" }
    func ready(_ req: Request, _ ws: WebSocket) {}
    func install(_ routes: Routes) {
        routes.webSocket("a", use: show)
        routes.webSocket("b", onUpgrade: show)
        routes.webSocket("c", use: { r in self.show(r) })
        routes.webSocket("d", shouldUpgrade: { r in self.show(r) })
        routes.get("e", onUpgrade: ready)
        routes.get("f", use: ready)
        routes.get("g", use: (show, show))
        routes.get("h", use: (show,))
        routes.on(use: { r in self.show(r) })
        routes.webSocket("i", onUpgrade: other.ready)
        routes.get("j", use: { r, ws in self.ready(r, ws) })
        routes.webSocket("k", onUpgrade: { r in self.show(r) })
        routes.webSocket("l", onUpgrade: { () in })
    }
}
""",
    )
    assert not q.attack_surface()
    assert not _routes(q)
