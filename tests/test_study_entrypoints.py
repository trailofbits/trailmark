"""Regression cases distilled from real software conventions, without project dependencies."""

from pathlib import Path

import pytest

from tests.parse_work import count_work
from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _engine(tmp_path: Path, name: str, text: str) -> QueryEngine:
    (tmp_path / name).write_text(text)
    return QueryEngine.from_directory(str(tmp_path), language="auto")


@pytest.mark.parametrize(
    ("file", "source", "expected"),
    [
        (
            "main.lua",
            "function love.run() end\nfunction love.update(dt) end\nfunction other.draw() end",
            {"main:love.run", "main:love.update"},
        ),
        (
            "App.hs",
            "module Handler.App where\n"
            "import Import\n"
            "getCardR :: Handler Text\n"
            "getCardR = load\n"
            "postCardR :: IO Bool\n"
            "postCardR = pure False",
            {"App:getCardR"},
        ),
        (
            "Other.hs",
            "module Other where\nimport Import\ngetCardR :: Handler Text\ngetCardR = load",
            set(),
        ),
        (
            "Api.hs",
            "module Api where\n"
            "import Servant\n"
            "api :: Servant.Server API\n"
            "api = handler\n"
            "other :: ServerError\n"
            "other = err404",
            {"Api:api"},
        ),
        ("Model.hs", "module Model where\nserver :: Server Api\nserver = create", set()),
        (
            "state.sw",
            "library; struct State {} impl State { "
            "pub fn status(self) -> bool { true } fn helper(self) {} }",
            {"state:State.status"},
        ),
        (
            "server.erl",
            "-module(server).\n"
            "-behaviour(cowboy_websocket).\n"
            "-export([websocket_handle/2]).\n"
            "websocket_handle(Data, State) -> {ok, State}.",
            {"server:websocket_handle/2"},
        ),
        (
            "main.m",
            "@implementation AppDelegate\n"
            "- (void)applicationDidFinishLaunching:(NSNotification *)notice {}\n"
            "- (void)application:(NSApplication *)app openFiles:(NSArray *)names {}\n"
            "@end",
            {
                r"main\.m:AppDelegate.applicationDidFinishLaunching:",
                r"main\.m:AppDelegate.application:openFiles:",
            },
        ),
    ],
)
def test_platform_conventions(tmp_path: Path, file: str, source: str, expected: set[str]) -> None:
    engine = _engine(tmp_path, file, source)
    assert {e["node_id"] for e in engine.attack_surface()} == expected


def test_swift_delegates_require_owner_or_platform_signature(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        "desktop.swift",
        """
class Desktop: NSObject, NSApplicationDelegate {
    func applicationDidFinishLaunching(_ note: Notification) {}
    func application(_ app: NSApplication, open urls: [URL]) {}
}
class Fake {
    func applicationDidFinishLaunching(_ note: Notification) {}
    func application(_ app: NSApplication, open urls: [URL]) {}
}
class Mobile {
    func application(_ app: UIApplication,
        didRegisterForRemoteNotificationsWithDeviceToken token: Data) {}
    func application(_ app: UIApplication,
        configurationForConnecting session: UISceneSession, options: Options) {}
}
""",
    )
    hits = [e["node_id"] for e in engine.attack_surface()]
    assert len(hits) == 4
    assert all("Fake" not in h for h in hits)


def test_swiftui_url_callbacks_belong_to_view(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        "Screen.swift",
        """
import SwiftUI
struct Screen: View {
    var body: some View {
        Text("Hello").onOpenURL(perform: handle)
            .onOpenURL { url in receive(url) }
    }
    func handle(_ url: URL) {}
    func receive(_ url: URL) {}
}
struct Other {
    var body: some View { Text("Other").onOpenURL(perform: handle) }
    func handle(_ url: URL) {}
}
""",
    )
    tags = {e["node_id"] for e in engine.attack_surface()}
    assert len(tags) == 2
    assert "Screen:Screen.handle" in tags
    assert any("$lambda" in h for h in tags)
    assert len([f for f in engine.entrypoint_evidence() if f["rule"] == "swiftui.open_url"]) == 2
    assert len(engine.entrypoint_paths_to("Screen.receive")) == 1


def test_vapor_requires_import_and_typed_receiver(tmp_path: Path) -> None:
    body = """func configure(_ app: Application, _ other: Collection) throws {
    app.get("items") { req in list(req) }
    other.get("items") { req in list(req) }
}
"""
    assert not _engine(tmp_path, "routes.swift", body).attack_surface()
    engine = _engine(tmp_path, "routes.swift", "import Vapor\n" + body)
    assert len(engine.attack_surface()) == 1
    assert any(f["rule"] == "vapor.route" for f in engine.entrypoint_evidence())


def test_julia_do_callback_and_shadowed_http(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        "app.jl",
        """module Service
using HTTP
function start()
    Base.Experimental.@sync begin
        HTTP.listen!(8080) do stream
            consume(stream)
        end
    end
end
function ignore(HTTP)
    HTTP.serve!(8080) do req
        consume(req)
    end
end
end
""",
    )
    assert len(engine.attack_surface()) == 1
    assert "<lambda>" in engine.attack_surface()[0]["node_id"]
    assert any(f["rule"] == "script.handler" for f in engine.entrypoint_evidence())


def test_aiken_legacy_and_commented_handlers(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        "legacy.ak",
        """validator {
  fn spend(d, r, ctx) -> Bool { True }
  fn helper(r) -> Bool { True }
}
fn mint(a,b,c) { True }
""",
    )
    assert len(engine.attack_surface()) == 1
    assert engine.attack_surface()[0]["node_id"].endswith(".spend")
    engine = _engine(
        tmp_path,
        "legacy.ak",
        """validator example(token: Int) {
  // Parameters supplied by dispatch
  spend(a, b, c, d) { True }
  else(_) { fail }
}
""",
    )
    assert {e["node_id"] for e in engine.attack_surface()} == {
        "legacy:example.spend",
        "legacy:example.else",
    }
    assert engine.parse_diagnostics()
    assert (
        QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True).attack_surface()
        == engine.attack_surface()
    )


def test_cairo_component_syntax_recovery(tmp_path: Path) -> None:
    source = """#[starknet::contract]
mod App {
    component!(path: Part, storage: part, event: Event);
    #[abi(embed_v0)]
    impl Mixin = Part::Mixin<ContractState>;
    impl Internal = Part::Internal<ContractState>;
    #[storage]
    pub struct Storage {
        pub count: u32,
    }
    #[constructor]
    fn constructor(ref self: ContractState) {}
    fn helper(ref self: ContractState) {}
}
"""
    # Bound the backward attribute scan even if it runs past the start of the file.
    engine, _ = count_work(lambda: _engine(tmp_path, "app.cairo", source), max_work=100_000)
    assert [e["node_id"].split(".")[-1] for e in engine.attack_surface()] == ["constructor"]
    assert engine.parse_diagnostics()
    assert (
        QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True).attack_surface()
        == engine.attack_surface()
    )


def test_vapor_grouped_handler_requires_unique_method(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        "Routes.swift",
        """import Vapor
struct Controller {
    func install(drop: Droplet, other: Service) {
        let group = drop.grouped("app")
        group.get("one", handler: show)
        let shadowed = other.load()
        group.get("two", handler: shadowed)
        group.get("three", handler: overloaded)
        group.get("four", handler: wrongType)
        let unrelated = other.grouped("app")
        unrelated.get("five") { req in show(req) }
    }
    func show(_ req: Request) {}
    func shadowed(_ req: Request) {}
    func overloaded(_ req: Request) {}
    func overloaded(_ req: String) {}
    func wrongType(_ value: String) {}
}
""",
    )
    assert [e["node_id"] for e in engine.attack_surface()] == ["Routes:Controller.show"]
    sites = [e for e in engine.entrypoint_evidence() if e["rule"] == "vapor.route"]
    assert [s["location"]["start_line"] for s in sites] == [5]


def test_vapor_router_parameters(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        "App.swift",
        """import Vapor
func routes(_ router: Vapor.Router) {
    do {
        let router = unrelated
        router.get("ignore") { request in ignore(request) }
    }
    do {
        router.get("hello") { request in hello(request) }
    }
}
struct Routes {
    func build<B: RouteBuilder>(_ builder: B) {
        builder.post("create") { request in create(request) }
    }
    func unrelated<B>(_ builder: B) {
        builder.post("ignored") { request in create(request) }
    }
}
""",
    )
    assert len(engine.attack_surface()) == 2


@pytest.mark.parametrize(
    "attribute", ["#[abi(embed_v0)]", "#[abi( embed_v0 )]\n", "#[abi(embed_v0)]\n    // mixin"]
)
def test_cairo_masked_alias_does_not_expose_private_impl(tmp_path: Path, attribute: str) -> None:
    engine = _engine(
        tmp_path,
        "app.cairo",
        """#[starknet::contract]
mod App {
    component!(path: Part, storage: part, event: Event);
    #[abi(embed_v0)]
    impl Mixin = Part::Mixin<ContractState>;
    impl Internal of Service<ContractState> {
        fn helper(self: @ContractState) {}
    }
}
""".replace("#[abi(embed_v0)]", attribute),
    )
    assert "helper" in engine.to_json()
    assert engine.attack_surface() == []


@pytest.mark.parametrize(
    ("package", "head", "expected"),
    [
        ("regal.rules.style", "report contains violation", True),
        ("app.rules", "report contains violation", False),
        ("regal.rules.style", "report", False),
    ],
)
def test_regal_report_is_a_set_in_a_rule_package(
    tmp_path: Path, package: str, head: str, expected: bool
) -> None:
    engine = _engine(
        tmp_path, "lint.rego", f'package {package}\n{head} if {{ violation := "msg" }}'
    )
    assert bool(engine.attack_surface()) is expected


def test_cairo_component_retry_accepts_body_errors_only(tmp_path: Path) -> None:
    from trailmark.parse import parse_file
    from trailmark.parsers.cairo.parser import CairoParser, declaration_root

    source = """#[starknet::contract]
mod App {
    component!(path: Part, storage: part, event: Event);
    #[constructor]
    fn constructor(ref self: ContractState) {
        if let Option::Some(value) = input { handle(value); }
    }
    fn helper(ref self: ContractState) {}
}
"""
    engine = _engine(tmp_path, "app.cairo", source)
    (entry,) = engine.attack_surface()
    assert entry["node_id"].endswith(".constructor")
    path = tmp_path / "app.cairo"
    graph = parse_file(str(path))
    assert graph.nodes[entry["node_id"]].location.start_line == 5
    assert graph.parse_diagnostics
    with pytest.raises(ValueError, match="diagnostic"):
        parse_file(str(path), strict=True)

    parser = CairoParser()._parser
    for damaged in [
        source.replace("constructor(ref", "constructor(!ref"),
        source.split("    }")[0],
    ]:
        data = damaged.encode()
        original = parser.parse(data).root_node
        assert declaration_root(parser, data, original) == original
