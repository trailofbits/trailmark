"""Vapor route bindings must retain both the handler owner and each registration site."""

from pathlib import Path

import pytest

from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _bindings(tmp_path: Path, source: str) -> list[tuple[int, str]]:
    path = tmp_path / "Routes.swift"
    path.write_text(source)
    engine = QueryEngine.from_directory(str(tmp_path), language="swift")
    assert engine.parse_diagnostics() == []
    sites = []
    for evidence in engine.entrypoint_evidence():
        if evidence["rule"] != "vapor.route":
            continue
        assert evidence["reported"] and evidence["binding"] == "resolved"
        assert evidence["basis"] == "heuristic"
        assert evidence["unresolved"] == ["runtime_activation"]
        location = evidence["location"]
        line = location["start_line"]
        text = source.splitlines()[line - 1]
        assert location == {
            "file_path": str(path),
            "start_line": line,
            "end_line": line,
            "start_col": len(text) - len(text.lstrip()),
            "end_col": len(text.encode()),
        }
        sites.append((line, evidence["node_id"]))
    assert {e["node_id"] for e in engine.attack_surface()} == {node for _, node in sites}
    return sorted(sites)


def test_grouped_controller_routes_keep_their_own_sites(tmp_path: Path) -> None:
    source = """import Vapor
struct Users: RouteCollection {
    func boot(routes: RoutesBuilder) throws {
        let users = routes.grouped("users")
        users.get(use: list)
        users.post("new", use: self.create)
        users.on(.GET, "all", use: list /* same handler */)
    }
    func list(req: Request) async throws -> String { "list" }
    func create(_ req: Vapor.Request) -> String { "create" }
}
struct Other {
    func list(req: Request) -> String { "other" }
}
"""
    assert _bindings(tmp_path, source) == [
        (5, "Routes:Users.list"),
        (6, "Routes:Users.create"),
        (7, "Routes:Users.list"),
    ]
    assert _bindings(tmp_path, source.replace("import Vapor", "")) == []
    assert _bindings(tmp_path, source.replace("RoutesBuilder", "Client")) == []
    assert _bindings(tmp_path, source.replace("let users", "var users")) == []


@pytest.mark.parametrize(
    ("builder", "verb"),
    [
        ("(_ routes: Vapor.Application)", "get"),
        ("(_ routes: Application)", "post"),
        ("(_ routes: Vapor.Routes)", "delete"),
        ("(_ routes: any RoutesBuilder)", "patch"),
        ("(_ routes: some Vapor.RoutesBuilder)", "put"),
        ("<R: Vapor.RoutesBuilder>(_ routes: R)", "delete"),
    ],
)
def test_only_typed_http_builders_accept_use(tmp_path: Path, builder: str, verb: str) -> None:
    source = f"""import Vapor
struct Users {{
    func install{builder} {{
        routes.{verb}("users", use: show)
    }}
    func show(req: Request) -> String {{ "ok" }}
}}
"""
    assert _bindings(tmp_path, source) == [(4, "Routes:Users.show")]
    assert _bindings(tmp_path, source.replace("use:", "using:")) == []
    assert _bindings(tmp_path, source.replace(f".{verb}(", ".webSocket(")) == []


def test_group_can_reuse_its_receiver_name(tmp_path: Path) -> None:
    source = """import Vapor
struct Users {
    func install(_ app: Application) {
        let app = app.grouped("users")
        app.on(.GET, use: show)
    }
    func show(req: Request) -> String { "member" }
}
"""
    assert _bindings(tmp_path, source) == [(5, "Routes:Users.show")]
    assert _bindings(tmp_path, source.replace(".GET, ", "")) == []
    assert _bindings(tmp_path, source.replace(".GET, ", "body: .stream, ")) == []
    assert _bindings(tmp_path, source.replace("install(", "install<Application: Client>(")) == []
    custom = source.replace("Users {", "Users<Application: Client> {")
    assert _bindings(tmp_path, custom) == []
    assert _bindings(tmp_path, custom.replace("Client", "RoutesBuilder")) == [
        (5, "Routes:Users.show")
    ]


def test_local_bindings_can_hide_a_method_or_router(tmp_path: Path) -> None:
    source = """import Vapor
struct Users {
    func install(_ app: Application, create: (Request) -> String) {
        app.post(use: create)
        app.post("explicit", use: self.create)
        app.get(use: show)
        func show(req: Request) -> String { "local" }
        do {
            let app = client
            app.get(use: self.show)
        }
        do {
            let create = fallback
            app.post("hidden", use: create)
        }
        app.get("public", use: self.show)
    }
    func create(req: Request) -> String { "new" }
    func show(req: Request) -> String { "member" }
}
"""
    assert _bindings(tmp_path, source) == [(5, "Routes:Users.create"), (16, "Routes:Users.show")]


def test_local_types_do_not_impersonate_vapor(tmp_path: Path) -> None:
    source = """import Vapor
struct Users {
    func install(_ app: RoutesBuilder) {
        app.get(use: show)
    }
    func show(req: Request) -> String { "ok" }
}
struct RoutesBuilder {}
typealias Request = String
"""
    assert _bindings(tmp_path, source) == []
    qualified = source.replace("_ app: RoutesBuilder", "_ app: Vapor.RoutesBuilder")
    assert _bindings(tmp_path, qualified) == []
    assert _bindings(tmp_path, qualified.replace("req: Request", "req: Vapor.Request")) == [
        (4, "Routes:Users.show")
    ]
    assert _bindings(tmp_path, source.replace("typealias Request = String", "")) == []
    hidden_module = qualified.replace("typealias Request = String", "enum Vapor {}")
    assert _bindings(tmp_path, hidden_module) == []


def test_unknown_or_ambiguous_handlers_do_not_qualify(tmp_path: Path) -> None:
    source = """import Vapor
struct Users {
    func install(_ app: Application) {
        app.get(use: other.show)
        app.get(use: overloaded)
        app.get(use: wrong)
        app.get(use: many)
        app.get(use: missing)
        app.get(use: show, extra: 1)
    }
    func show(_ request: Request) -> String { "ok" }
    func overloaded(_ request: Request) -> String { "first" }
    func overloaded(_ request: String) -> String { "second" }
    func wrong(_ request: Client.Request) -> String { "wrong" }
    func many(_ request: Request, _ id: Int) -> String { "many" }
}
"""
    assert _bindings(tmp_path, source) == []
